"""核对 V2 日志归属、脱敏和 CLI 回调等待边界。"""

from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from tui_stream_diagnostics import StreamDiagnostics


class StreamDiagnosticsTests(TestCase):
    """用独立快照和原生回调钩子验证停滞证据。"""

    def test_summary_only_accepts_current_attempt_and_allowlisted_metadata(self):
        """同一提供方回执号复用时仍拒绝旧许可和修复前数据。@return 无。"""
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            step = SimpleNamespace(native=("原生轮", 1))
            handle = SimpleNamespace(reservation={"account_id": 13, "environment_id": "fixture",
                "generation": 2, "reservation_id": "准备编号"}, completed=False,
                actor=SimpleNamespace(step=step))
            direct = SimpleNamespace(opening_path=directory / "flower-agent-opening.json")
            trace = StreamDiagnostics("控制轮")
            trace.permit(step, 42, "第一笔")
            trace.request_id = "req_fixture"
            raw = {"scope": "第一笔", "pid": 42, "request": "req_fixture", "last_event": "message_stop",
                   "message_stop_at_ms": 10, "bytes_read": 100, "input_bytes": 24, "payload": "敏感样例"}
            callback = {"id": "控制轮", "turn": "原生轮", "step": 1, "retrying": False,
                        "phase": "iterator_wait", "iterator_wait_at_ms": 13, "last_chunk": "敏感样例"}
            for name, snapshot in (("flower-stream-read.json", raw), ("flower-stream-callback.json", callback)):
                file = directory / name
                file.write_text(json.dumps(snapshot))
                file.chmod(0o600)
            log = StringIO()
            with redirect_stderr(log):
                trace.emit(handle, direct, "source_returned")
                trace.permit(step, 42, "第二笔", "重试编号")
                trace.request_id = "req_fixture"
                trace.emit(handle, direct, "source_returned")
                raw.update(scope="第二笔", pid=99)
                (directory / "flower-stream-read.json").write_text(json.dumps(raw))
                trace.emit(handle, direct, "source_returned")
            first, repair, wrong_pid = map(json.loads, log.getvalue().splitlines())
            self.assertEqual(first["raw"]["last_event"], "message_stop")
            self.assertEqual(first["callback"], {"phase": "iterator_wait", "iterator_wait_at_ms": 13})
            self.assertEqual(first["attempt_id"], handle.reservation["reservation_id"])
            self.assertEqual(repair["attempt_id"], "重试编号")
            self.assertIsNone(repair["raw"])
            self.assertIsNone(repair["callback"])
            self.assertIsNone(wrong_pid["raw"])
            self.assertNotIn("敏感样例", log.getvalue())

    def test_cli_records_pending_chunk_and_end_even_when_callback_hangs(self):
        """挂起真实 Mod 的异步回调，核对发送、确认及关闭时的观测。@return 无。"""
        script = r"""
import assert from 'node:assert/strict'
import { register } from './session.mjs'
const hooks = new Map()
register((event, ...args) => { hooks.set(event, args.at(-1)); return {catch() {}} })
const ok = {ok:true, text:'{}'}
const pending = {}
const records = []
let scope = {id:'step-1',stream_diagnostics:true}
const context = {
  fs: {
    async read() { return JSON.stringify(scope) },
    async write(path, raw) { assert.equal(path, '/private/flower-stream-callback.json'); records.push(JSON.parse(raw)) },
  },
  http: { async fetch(url) {
    const action = url.split('/').at(-1)
    if (action === 'begin' || !scope.stream_diagnostics) return ok
    return new Promise(resolve => { pending[action] = () => resolve(ok) })
  } },
}
async function* nativeStep() {
  yield {kind:'text',text:'敏感样例'}
  return {stopReason:'end_turn',answer:'敏感样例',usage:{}}
}
const hook = hooks.get('turn.step')
const step = hook(context, {turnId:'turn',index:0}, nativeStep)
const chunk = step.next()
await new Promise(resolve => setTimeout(resolve, 1050))
assert.equal(records.at(-1).phase, 'chunk_wait')
assert.equal(records.at(-1).last_chunk, 'text')
assert.ok(records.at(-1).chunk_sent_at_ms)
assert.equal(records.at(-1).chunk_ack_at_ms, undefined)
pending['direct-chunk']()
assert.equal((await chunk).value.text, '敏感样例')
const end = step.next()
while (!pending.end) await new Promise(resolve => setImmediate(resolve))
assert.equal(records.at(-1).phase, 'end_wait')
assert.ok(records.at(-1).chunk_ack_at_ms)
assert.ok(records.at(-1).end_sent_at_ms)
assert.equal(records.at(-1).end_ack_at_ms, undefined)
pending.end()
assert.equal((await end).value.answer, '敏感样例')
assert.equal(records.at(-1).phase, 'end_ack')
assert.ok(records.at(-1).end_ack_at_ms)
assert.ok(!JSON.stringify(records).includes('敏感样例'))
const writes = records.length
scope = {id:'step-2'}
const disabled = hook(context, {turnId:'next',index:0}, nativeStep)
await disabled.next()
await disabled.next()
assert.equal(records.length, writes)
"""
        hook = Path(__file__).with_name("tui-mod") / "hooks/session.js"
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            bindings = {"endpoint": "http://127.0.0.1", "bearer": "fixture", "direct": True,
                        "controlPath": "/private/flower-control.json", "startupFailurePath": "unused",
                        "failurePath": "unused", "startupTracePath": "unused"}
            (directory / "binding.mjs").write_text("\n".join(
                f"export const {name} = {json.dumps(value)}" for name, value in bindings.items()))
            (directory / "session.mjs").write_text(hook.read_text().replace("'./binding.js'", "'./binding.mjs'"))
            result = run(["node", "--input-type=module", "-"], input=script, cwd=folder,
                         capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
