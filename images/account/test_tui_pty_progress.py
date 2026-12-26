"""验证无 preload 受管 CLI（2.1.354）旁路 PTY 思考进度解析、隔离与 fail-open 边界。"""

from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from threading import Condition, Event, Lock
from time import time_ns
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from tui_direct import DirectModel, MODEL_PATHS
from tui_messages import WireStep, wire_events
from tui_pty_progress import PtyThinkingScreen, parse_thinking_tokens_line
import tui_session
from tui_session import _Actor


def _make_direct_actor(*, cli_version: str = "2.1.354", stream: bool = True):
    """构造最小直发测试宿主与步骤对象。

    @param cli_version 受管 CLI 版本号（2.1.354 为无 preload，2.1.293 为 preload）。
    @param stream 是否流式请求。
    @return (actor, direct, step, claim, published) 元组。
    """
    changed = Condition()
    published = []
    future = time_ns() // 1_000_000 + 90_000
    claim = SimpleNamespace(
        kind="new",
        stream=stream,
        direct_options={},
        opening_usage_placeholder=False,
        reservation={
            "account_id": 1, "environment_id": "a" * 32, "generation": 1,
            "reservation_id": "res-pty", "deadline_unix_ms": future,
        },
        quota_headers={},
        tools=[],
        account_token="tok-local",
        expires_at=future,
        signature_exchange=None,
    )
    step = WireStep([])
    step.native = ("turn-1", 1)
    step.native_model = "claude-opus-4-6"

    actor = SimpleNamespace(
        changed=changed,
        dead=Event(),
        startup_complete=Event(),
        cli_version=cli_version,
        oauth_file=True,
        step=step,
        claim=claim,
        cold_history=None,
        agent_offer=None,
        identity=("1", "a" * 32, 1),
        agent_messages=None,
        web_search=None,
        process=SimpleNamespace(pid=12345, poll=lambda: None),
        driver=SimpleNamespace(
            lock=Lock(),
            launcher=SimpleNamespace(direct_proxy=Mock(return_value="socks5h://127.0.0.1:1080")),
        ),
        abort=Mock(),
        _main_request=Mock(return_value=True),
        _advance_tool_receipts=Mock(),
        room_lease=Mock(),
        _claim_model_step=Mock(side_effect=lambda s: setattr(s, "claimed", True)),
        _observe=Mock(side_effect=lambda s, ev: s.observe(ev)),
        _publish=Mock(side_effect=lambda frames: published.extend(frames)),
    )
    actor.startup_complete.set()
    direct = DirectModel(actor)
    direct.started.set()
    return actor, direct, step, claim, published


def _decode_sse(frames: list[bytes]) -> list[dict]:
    """解析已发布 SSE 帧中的 JSON 事件列表。@param frames 原始字节帧列表。@return 事件字典列表。"""
    return [data for raw in frames for _, data in wire_events(BytesIO(raw)) if isinstance(data, dict)]


class PtyThinkingParserTests(TestCase):
    """核对单行思考计数解析与轻量 VT100 虚拟屏渲染边界。"""

    def test_parse_thinking_tokens_line_formats_and_exclusions(self):
        """准确解析整数、千分位与 k/M 缩写，严格拒绝 thought/非思考/超界文本。"""
        self.assertEqual(parse_thinking_tokens_line("✽ Pondering… (0s · ↓ 25 tokens · thinking)"), 25)
        self.assertEqual(parse_thinking_tokens_line("✢ Pondering… (3s · ↓ 427 tokens · thinking)"), 427)
        self.assertEqual(parse_thinking_tokens_line("· Pondering… (1m 5s · ↓ 1,234 tokens · thinking)"), 1234)
        self.assertEqual(parse_thinking_tokens_line("· Pondering… (5s · ↓ 5.0k tokens · thinking)"), 5000)
        self.assertEqual(parse_thinking_tokens_line("· Pondering… (12s · ↓ 12.4K tokens · thinking)"), 12400)
        self.assertEqual(parse_thinking_tokens_line("· Pondering… (3m · ↓ 1.2M tokens · thinking)"), 1_200_000)
        self.assertEqual(
            parse_thinking_tokens_line("· Pondering… (2s · ↓ 80 tokens · thinking with high effort)"),
            80,
        )
        # 思考结束后、正文阶段、上传箭头、零值、无词边界及超界均必须返回 None。
        self.assertIsNone(parse_thinking_tokens_line("✻ Thought for 5s (↓ 5.0k tokens · thought for 5s)"))
        self.assertIsNone(parse_thinking_tokens_line("· Streaming… (5s · ↓ 5.0k tokens)"))
        self.assertIsNone(parse_thinking_tokens_line("· Uploading… (1s · ↑ 50 tokens · thinking)"))
        self.assertIsNone(parse_thinking_tokens_line("· Pondering… (0s · ↓ 0 tokens · thinking)"))
        self.assertIsNone(parse_thinking_tokens_line("· Pondering… (0s · ↓ 50 tokens · thinkingx)"))
        self.assertIsNone(parse_thinking_tokens_line("· Pondering… (0s · ↓ 999999999999999999 tokens · thinking)"))

    def test_partial_cursor_overwrite_matches_real_2_1_354_ink_frames(self):
        """还原 2.1.354 真实 Ink 局部光标覆写序列（只覆盖数字位不重绘整行）。"""
        screen = PtyThinkingScreen(rows=32, cols=100)
        # 初始完整渲染第 26 行
        f1 = (
            "\x1b[H\r\x1b[26B\x1b[38;5;174m✽\x1b[25G\x1b[38;5;248m↓\x1b[39m "
            "\x1b[38;5;248m25 tokens · thinking)\x1b[39m\x1b[32;1H\x1b[30;3H"
        ).encode()
        self.assertEqual(screen.feed(f1), 25)
        # 仅覆写两位数字 `25` -> `50`（不动左侧 `↓ ` 和右侧 ` tokens · thinking)`）
        f2 = b"\x1b[H\r\x1b[26C\x1b[26B\x1b[38;5;248m50\x1b[39m\x1b[32;1H\x1b[30;3H"
        self.assertEqual(screen.feed(f2), 50)
        # 进位扩展为 3 位数并重写后缀
        f3 = "\x1b[H\r\x1b[26C\x1b[26B\x1b[38;5;248m115 tokens · thinking)\x1b[39m\x1b[32;1H".encode()
        self.assertEqual(screen.feed(f3), 115)
        # 局部覆写后两位 `15` -> `90`
        f4 = b"\x1b[H\r\x1b[26B\x1b[28G90\x1b[39m\x1b[32;1H"
        self.assertEqual(screen.feed(f4), 190)
        # 切换到 k 缩写
        f5 = "\x1b[H\r\x1b[26C\x1b[26B\x1b[38;5;248m1.5k tokens · thinking)\x1b[39m\x1b[32;1H".encode()
        self.assertEqual(screen.feed(f5), 1500)
        # 思考切换为 thought 后不再命中
        f6 = "\x1b[H\r\x1b[26B\x1b[2K✻ Thought for 3s\x1b[32;1H".encode()
        self.assertIsNone(screen.feed(f6))

    def test_sync_output_framing_and_same_batch_transition(self):
        """DEC ?2026h/?2026l 半帧暂缓采样，同批次内闭合帧即使被后续切帧抹掉仍能保留最大值。"""
        screen = PtyThinkingScreen(rows=32, cols=100)
        part1 = "\x1b[?2026h\x1b[10;1H✽ Thinking… (↓ 42".encode()
        part2 = "0 tokens · thinking)\x1b[?2026l".encode()
        # 半帧未闭合前不采样
        self.assertIsNone(screen.feed(part1))
        self.assertEqual(screen.feed(part2), 420)

        # 同一个 os.read 批次内包含“闭合帧 1.2k”紧接“清空切帧 Thought for 2s”
        combined = (
            "\x1b[?2026h\x1b[10;1H\x1b[2K✽ Thinking… (↓ 1.2k tokens · thinking)\x1b[?2026l"
            "\x1b[?2026h\x1b[10;1H\x1b[2K✻ Thought for 2s\x1b[?2026l"
        ).encode()
        self.assertEqual(screen.feed(combined), 1200)

    def test_split_utf8_wide_chars_dirty_isolation_and_malformed_fuzz(self):
        """分片 UTF-8、宽字符覆写、旧行脏标记隔离及随机畸形控制字节均不崩溃且不串行。"""
        screen = PtyThinkingScreen(rows=32, cols=100)
        # 1) 宽字符 + 分片 UTF-8 跨 feed 拼接
        full = "\x1b[5;1H中文状态 ↓ 88 tokens · thinking)".encode("utf-8")
        cut = full.index("↓".encode("utf-8")) + 1
        self.assertIsNone(screen.feed(full[:cut]))
        self.assertEqual(screen.feed(full[cut:]), 88)

        # 2) 旧行不再脏后，仅更新其他无关行绝不重复命中旧行
        self.assertIsNone(screen.feed(b"\x1b[20;1Hunrelated status line"))

        # 3) 截断 CSI 遇新 ESC 恢复 & 未闭合 OSC 超上限自动恢复
        broken = (
            b"\x1b[99;99"  # 截断 CSI
            b"\x1b]0;" + b"x" * 5000  # 超长未闭合 OSC
            + "\x1b[8;1H\x1b[2K✽ Pondering… (↓ 310 tokens · thinking)".encode("utf-8")
        )
        self.assertEqual(screen.feed(broken), 310)

        # 4) reset_for_step 不仅清空脏行，也抹除网格中完整及半行旧思考计数，防止同行刷新或跨代补尾复活旧值
        self.assertEqual(
            screen.feed("\x1b[10;1H✽ Pondering… (5s · ↓ 5.0k tokens · thinking)\x1b[32;1H".encode("utf-8")),
            5000,
        )
        screen.reset_for_step()
        # 新步骤仅局部刷新同行第 1 列的动画图标，不得重新命中上一轮的 5000
        self.assertIsNone(screen.feed("\x1b[10;1H✻\x1b[32;1H".encode("utf-8")))
        # 旧步骤在 `↓ 5000 tokens` 处断包后换代，后续补齐 ` · thinking)` 也不得复活旧值
        self.assertIsNone(screen.feed("\x1b[11;1H✽ Pondering… (↓ 5000 tokens".encode("utf-8")))
        screen.reset_for_step()
        self.assertIsNone(screen.feed(" · thinking)\x1b[32;1H".encode("utf-8")))
        # 未闭合同步帧在换代时也被清零
        self.assertIsNone(screen.feed("\x1b[?2026h\x1b[9;1H↓ 777 tokens · thinking)".encode("utf-8")))
        screen.reset_for_step()
        self.assertIsNone(screen.feed(b"\x1b[?2026l"))

        # 5) 非同步局部覆写数字内部拆包（25 -> 5|0 与 427 -> 1|.|5|k| tokens...）绝不误采中间态
        split_screen = PtyThinkingScreen(rows=32, cols=100)
        self.assertEqual(
            split_screen.feed(
                "\x1b[H\r\x1b[26B\x1b[38;5;174m✽\x1b[25G\x1b[38;5;248m↓\x1b[39m "
                "\x1b[38;5;248m25 tokens · thinking)\x1b[39m\x1b[32;1H".encode("utf-8")
            ),
            25,
        )
        # 第一批停在数字 `5`，屏幕上短暂显示 `55`，必须暂缓采样
        self.assertIsNone(split_screen.feed(b"\x1b[H\r\x1b[26C\x1b[26B\x1b[38;5;248m5"))
        # 第二批补齐 `0` 并以控制序列定界，精确采样 50（55 永不出现）
        self.assertEqual(split_screen.feed(b"0\x1b[39m\x1b[32;1H"), 50)
        # 逐字节拆包 `1.5k` 覆写 `427`：数字/小数点/单位尾均暂缓，直到后缀到达一次性交付 1500
        self.assertEqual(
            split_screen.feed("\x1b[H\r\x1b[26C\x1b[26B427 tokens · thinking)\x1b[32;1H".encode("utf-8")),
            427,
        )
        self.assertIsNone(split_screen.feed(b"\x1b[H\r\x1b[26C\x1b[26B1"))
        self.assertIsNone(split_screen.feed(b"."))
        self.assertIsNone(split_screen.feed(b"5"))
        self.assertIsNone(split_screen.feed(b"k"))
        self.assertEqual(split_screen.feed(" tokens · thinking)\x1b[32;1H".encode("utf-8")), 1500)
        # CSI 序列内部拆包同样暂缓，闭合后正确采样
        self.assertIsNone(split_screen.feed(b"\x1b[H\r\x1b[26C\x1b[26B2.4k\x1b[39"))
        self.assertEqual(split_screen.feed(b"m\x1b[32;1H"), 2400)

        # 6) 未闭合 ?2026h 超过同步上限后自动恢复，避免永久锁死采样
        self.assertIsNone(screen.feed(b"\x1b[?2026h" + b"a" * (65 * 1024)))
        self.assertEqual(screen.feed("\x1b[12;1H↓ 180 tokens · thinking)".encode("utf-8")), 180)

        # 7) 畸形随机字节模糊输入绝不抛异常
        rng = random.Random(20260354)
        fuzz = bytes(rng.randrange(256) for _ in range(8192))
        screen.feed(fuzz)
        self.assertEqual(screen.feed("\x1b[2J\x1b[1;1H↓ 95 tokens · thinking)".encode("utf-8")), 95)


class DirectModelPtyThinkingIntegrationTests(TestCase):
    """验证 DirectModel + _Projection 无 preload 思考差值交付、窗口隔离与 2.1.293 零侵入。"""

    def test_354_streaming_monotonic_deltas_and_text_window_closure(self):
        """2.1.354 流式思考单调交付正向差值，正文/工具到达后关闭窗口防诱导串污染。"""
        actor, direct, step, _, published = _make_direct_actor(cli_version="2.1.354", stream=True)
        p1 = direct.permit({"url": MODEL_PATHS[0], "body": json.dumps({"model": "claude-opus-4-6", "stream": True})})
        # http_ok 尚未置位前，任何 PTY 进度都必须被忽略
        direct.observe_pty_thinking_tokens(999)
        direct.response({
            "ticket": p1["ticket"], "status": 200, "streaming": True,
            "requestId": "req_pty_1", "quotaHeaders": [],
        })
        gen = direct.pty_thinking_generation
        # 过期代际号（TOCTOU 残留）必须被拒绝
        direct.observe_pty_thinking_tokens(888, generation=gen - 1)

        # 第 1 个空思考分片：尚未有 PTY 计数，正常开块保活且不附带 estimated_tokens
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        # PTY 依次观测 25 -> 100 -> 80(回退忽略) -> 100(重复忽略) -> 427 -> 1500
        direct.observe_pty_thinking_tokens(25, generation=gen)
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        direct.observe_pty_thinking_tokens(100, generation=gen)
        direct.observe_pty_thinking_tokens(80, generation=gen)
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        direct.observe_pty_thinking_tokens(100, generation=gen)
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        direct.observe_pty_thinking_tokens(427, generation=gen)
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        direct.observe_pty_thinking_tokens(1500, generation=gen)
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})

        # 签名闭合后进入正文；正文阶段即使 PTY 出现诱导串 9999 也必须被拒绝
        direct.observe(
            {"turn": "turn-1", "step": 1, "blocks": [{"type": "thinking", "thinking": "", "signature": "sig-1"}]},
            signed=True,
        )
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "text", "index": 1, "text": "done"}})
        direct.observe_pty_thinking_tokens(9999, generation=gen)
        self.assertEqual(direct._pty_thinking_total, 1500)

        events = _decode_sse(published)
        thinking_deltas = [
            ev["delta"] for ev in events
            if ev.get("type") == "content_block_delta" and ev["delta"].get("type") == "thinking_delta"
        ]
        self.assertEqual(
            thinking_deltas,
            [
                {"type": "thinking_delta", "thinking": ""},
                {"type": "thinking_delta", "thinking": "", "estimated_tokens": 25},
                {"type": "thinking_delta", "thinking": "", "estimated_tokens": 75},
                {"type": "thinking_delta", "thinking": ""},
                {"type": "thinking_delta", "thinking": "", "estimated_tokens": 327},
                {"type": "thinking_delta", "thinking": "", "estimated_tokens": 1073},
            ],
        )
        # 所有正向差值之和精确等于观测累计值 1500
        self.assertEqual(sum(d.get("estimated_tokens", 0) for d in thinking_deltas), 1500)
        # 签名闭合仅发 signature_delta + content_block_stop，无多余合成思考帧
        sig_deltas = [
            ev["delta"] for ev in events
            if ev.get("type") == "content_block_delta" and ev["delta"].get("type") == "signature_delta"
        ]
        self.assertEqual(sig_deltas, [{"type": "signature_delta", "signature": "sig-1"}])

    def test_multi_turn_reset_non_stream_and_preload_293_untouched(self):
        """多轮切换独立归零；非流式与 WebSearch 忽略 PTY 进度；2.1.293 preload 路径完全零侵入。"""
        # 1) 多轮独立归零
        actor, direct, step1, claim, published = _make_direct_actor(cli_version="2.1.354", stream=True)
        p1 = direct.permit({"url": MODEL_PATHS[0], "body": json.dumps({"model": "claude-opus-4-6", "stream": True})})
        direct.response({"ticket": p1["ticket"], "status": 200, "streaming": True, "requestId": "req_t1", "quotaHeaders": []})
        gen1 = direct.pty_thinking_generation
        direct.observe_pty_thinking_tokens(600, generation=gen1)
        direct.observe({"turn": "turn-1", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        direct.release_completed(claim)

        step2 = WireStep([])
        step2.native = ("turn-2", 1)
        step2.native_model = "claude-opus-4-6"
        actor.step = step2
        published.clear()
        p2 = direct.permit({"url": MODEL_PATHS[0], "body": json.dumps({"model": "claude-opus-4-6", "stream": True})})
        direct.response({"ticket": p2["ticket"], "status": 200, "streaming": True, "requestId": "req_t2", "quotaHeaders": []})
        gen2 = direct.pty_thinking_generation
        self.assertGreater(gen2, gen1)
        direct.observe_pty_thinking_tokens(40, generation=gen2)
        direct.observe({"turn": "turn-2", "step": 1, "chunk": {"kind": "thinking", "index": 0, "text": ""}})
        turn2_deltas = [
            ev["delta"] for ev in _decode_sse(published)
            if ev.get("type") == "content_block_delta" and ev["delta"].get("type") == "thinking_delta"
        ]
        self.assertEqual(turn2_deltas, [{"type": "thinking_delta", "thinking": "", "estimated_tokens": 40}])

        # 2) 非流式（stream=False）完全不采纳 PTY 进度
        _, non_stream_direct, _, _, _ = _make_direct_actor(cli_version="2.1.354", stream=False)
        pn = non_stream_direct.permit({"url": MODEL_PATHS[0], "body": json.dumps({"model": "claude-opus-4-6", "stream": True})})
        non_stream_direct.response({"ticket": pn["ticket"], "status": 200, "streaming": True, "requestId": "req_ns", "quotaHeaders": []})
        non_stream_direct.observe_pty_thinking_tokens(120, generation=non_stream_direct.pty_thinking_generation)
        self.assertEqual(non_stream_direct._pty_thinking_total, 0)

        # 3) 2.1.293（uses_preload=True）完全忽略 PTY 旁路进度，走原 preload 通道
        _, direct_293, _, _, _ = _make_direct_actor(cli_version="2.1.293", stream=True)
        self.assertTrue(direct_293.uses_preload)
        p293 = direct_293.permit({"url": MODEL_PATHS[0], "body": json.dumps({"model": "claude-opus-4-6", "stream": True})})
        direct_293.response({"ticket": p293["ticket"], "status": 200, "streaming": True, "requestId": "req_293", "quotaHeaders": []})
        direct_293.observe_pty_thinking_tokens(500)
        self.assertEqual(direct_293._pty_thinking_total, 0)
        self.assertEqual(direct_293.thinking_progress(0, 1), (None, None))

        # 4) WebSearch 激活期间拒绝 PTY 思考计数
        actor_ws, direct_ws, _, _, _ = _make_direct_actor(cli_version="2.1.354", stream=True)
        pws = direct_ws.permit({"url": MODEL_PATHS[0], "body": json.dumps({"model": "claude-opus-4-6", "stream": True})})
        direct_ws.response({"ticket": pws["ticket"], "status": 200, "streaming": True, "requestId": "req_ws", "quotaHeaders": []})
        actor_ws.web_search = object()
        direct_ws.observe_pty_thinking_tokens(300, generation=direct_ws.pty_thinking_generation)
        self.assertEqual(direct_ws._pty_thinking_total, 0)

        # 5) 400 签名修复重试 permit 时重置代际号与累计计数
        _, direct_retry, _, claim_retry, _ = _make_direct_actor(cli_version="2.1.354", stream=True)
        repaired_body = json.dumps({"model": "claude-opus-4-6", "stream": True, "messages": [{"role": "user", "content": "ok"}]}).encode()
        claim_retry.signature_exchange = Mock(return_value=(repaired_body, "repair-1"))
        bad_body = json.dumps({
            "model": "claude-opus-4-6", "stream": True,
            "messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": "bad"}]}],
        })
        pr1 = direct_retry.permit({"url": MODEL_PATHS[0], "body": bad_body})
        direct_retry.response({"ticket": pr1["ticket"], "status": 400, "streaming": False, "requestId": "req_r1", "quotaHeaders": []})
        self.assertEqual(
            direct_retry.resolve_pending_error({
                "turn": "turn-1", "step": 1,
                "errorText": "API Error: 400 messages.0.content.0: Invalid `signature` in `thinking` block",
                "errorTextTruncated": False,
            }),
            {"repair": True},
        )
        gen_before_retry = direct_retry.pty_thinking_generation
        pr2 = direct_retry.permit({"url": MODEL_PATHS[0], "body": repaired_body.decode()})
        self.assertGreater(direct_retry.pty_thinking_generation, gen_before_retry)
        direct_retry.response({"ticket": pr2["ticket"], "status": 200, "streaming": True, "requestId": "req_r2", "quotaHeaders": []})
        direct_retry.observe_pty_thinking_tokens(77, generation=direct_retry.pty_thinking_generation)
        self.assertEqual(direct_retry.thinking_progress(0, 1), (77, None))


class ActorPtyLoopWiringTests(TestCase):
    """使用真实 PTY 验证 _Actor 监护循环接线、2.1.293 零实例与 fail-open 熔断。"""

    def _run_actor(self, folder: str, cli_version: str, on_launch):
        home, mod = Path(folder) / "home", Path(folder) / "mod"
        for path in (home, home / ".claude", mod):
            path.mkdir(mode=0o700)
        stopped = Event()
        terminals = []

        def stop():
            stopped.set()
            while terminals:
                os.close(terminals.pop())

        process = SimpleNamespace(
            pid=23456,
            poll=lambda: 0 if stopped.is_set() else None,
            terminate=stop, kill=stop, wait=Mock(return_value=0),
        )
        reservation = {
            "session_id": "pty-wiring-fixture",
            "reservation_id": "res-pty-wiring",
            "cli_version": cli_version,
            "deadline_unix_ms": int((time.time() + 300) * 1000),
        }
        launcher = SimpleNamespace(
            session_paths=lambda command: (home, mod),
            direct_proxy=Mock(return_value="socks5h://127.0.0.1:1080"),
        )
        driver = SimpleNamespace(
            lock=Lock(),
            managed_oauth=False,
            direct_mode=True,
            launcher=launcher,
            last_started_cli=None,
        )
        actor = _Actor(
            driver, (1, "env", 1, 1, "pty-wiring-fixture"), reservation,
            {"model": "claude-opus-4-6"}, "合成问题", Mock(),
        )
        driver._retire = lambda current: current.retired.set()

        def start(*args, **kwargs):
            dup_fd = os.dup(kwargs["terminal_fd"])
            terminals.append(dup_fd)
            on_launch(actor, dup_fd)
            return process

        launcher.launch_session = start
        handle = SimpleNamespace(
            tools=[], kind="new", stream=True, account_token=None,
            history="history", answers={}, disconnected=None, direct_options={},
            reservation=reservation,
        )
        actor.claim = handle
        self.addCleanup(actor.abort)
        return actor, handle

    def test_actor_pty_loop_tracks_354_and_skips_screen_for_293(self):
        """2.1.354 真实 PTY 字节流经 _Actor 循环喂入 DirectModel；2.1.293 不实例化虚拟屏。"""
        slave_holder = []

        def on_launch_354(actor, fd):
            slave_holder.append(fd)
            actor.ready.set()
            actor.direct.started.set()
            os.write(fd, "❯ ".encode("utf-8"))

        with TemporaryDirectory() as folder:
            actor, handle = self._run_actor(folder, "2.1.354", on_launch_354)
            actor.start({})
            self.assertTrue(actor.startup_complete.wait(3))
            step = WireStep([])
            with actor.changed:
                actor.step = step
                actor.direct.step = step
                actor.direct._pty_thinking_step = step
                actor.direct._pty_thinking_closed = False
                actor.direct.http_ok = True
                actor.direct._pty_thinking_gen += 1
            fd = slave_holder[0]
            os.write(
                fd,
                "\x1b[H\r\x1b[26B✽\x1b[25G↓ 25 tokens · thinking)\x1b[32;1H".encode("utf-8"),
            )
            os.write(
                fd,
                "\x1b[H\r\x1b[26C\x1b[26B1.5k tokens · thinking)\x1b[32;1H".encode("utf-8"),
            )
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and actor.direct._pty_thinking_total < 1500:
                time.sleep(0.02)
            self.assertEqual(actor.direct._pty_thinking_total, 1500)
            actor.abort()
            self.assertTrue(actor.retired.wait(3))

        # 2.1.293（uses_preload=True）及独立 WebSearch 会话均不实例化 PtyThinkingScreen
        with TemporaryDirectory() as folder, patch.object(tui_session, "PtyThinkingScreen") as screen_cls:
            actor_293, _ = self._run_actor(folder, "2.1.293", on_launch_354)
            actor_293.start({})
            self.assertTrue(actor_293.startup_complete.wait(3))
            screen_cls.assert_not_called()
            actor_293.abort()
            self.assertTrue(actor_293.retired.wait(3))

        with TemporaryDirectory() as folder, patch.object(tui_session, "PtyThinkingScreen") as screen_cls:
            actor_ws, _ = self._run_actor(folder, "2.1.354", on_launch_354)
            actor_ws.web_search = SimpleNamespace(query="q", allowed_domains=None, blocked_domains=None)
            actor_ws.start({})
            self.assertTrue(actor_ws.startup_complete.wait(3))
            screen_cls.assert_not_called()
            actor_ws.abort()
            self.assertTrue(actor_ws.retired.wait(3))

    def test_actor_pty_loop_rejects_stale_bytes_when_generation_switches_during_os_read(self):
        """os.read 期间并发切代时，旧步骤残余 PTY 字节因代际快照过期被拒，不污染新步骤。"""
        slave_holder = []
        switched = Event()
        real_read = os.read

        def on_launch(actor, fd):
            slave_holder.append(fd)
            actor.ready.set()
            actor.direct.started.set()
            os.write(fd, "❯ ".encode("utf-8"))

        with TemporaryDirectory() as folder:
            actor, _ = self._run_actor(folder, "2.1.354", on_launch)
            new_step = WireStep([])

            def intercept_read(fd, size):
                chunk = real_read(fd, size)
                if b"5000 tokens" in chunk and not switched.is_set():
                    # 模拟 os.read 返回旧步骤字节后、采纳前，HTTP 线程已完成新步骤 200 SSE 切代。
                    with actor.changed:
                        actor.step = new_step
                        actor.direct.step = new_step
                        actor.direct._pty_thinking_step = new_step
                        actor.direct._pty_thinking_closed = False
                        actor.direct._pty_thinking_total = 0
                        actor.direct._pty_thinking_emitted = 0
                        actor.direct.http_ok = True
                        actor.direct._pty_thinking_gen += 1
                    switched.set()
                return chunk

            with patch.object(tui_session.os, "read", side_effect=intercept_read):
                actor.start({})
                self.assertTrue(actor.startup_complete.wait(3))
                fd = slave_holder[0]
                os.write(
                    fd,
                    "\x1b[H\r\x1b[26B✽\x1b[25G↓ 5000 tokens".encode("utf-8"),
                )
                self.assertTrue(switched.wait(3))
                # 切代后旧帧后半段 ` · thinking)` 才到达，不得与残留半行拼接复活 5000
                time.sleep(0.1)
                os.write(fd, " · thinking)\x1b[32;1H".encode("utf-8"))
                time.sleep(0.15)
                self.assertEqual(actor.direct._pty_thinking_total, 0)
                os.write(fd, "\x1b[H\r\x1b[26B✻\x1b[32;1H".encode("utf-8"))
                time.sleep(0.15)
                self.assertEqual(actor.direct._pty_thinking_total, 0)
                # 新步骤写入真实新计数后正常采纳
                os.write(
                    fd,
                    "\x1b[H\r\x1b[26B✽\x1b[25G↓ 60 tokens · thinking)\x1b[32;1H".encode("utf-8"),
                )
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and actor.direct._pty_thinking_total < 60:
                    time.sleep(0.02)
                self.assertEqual(actor.direct._pty_thinking_total, 60)
                actor.abort()
                self.assertTrue(actor.retired.wait(3))

    def test_actor_pty_loop_fail_open_when_screen_feed_raises(self):
        """旁路虚拟屏抛异常时严格 fail-open，记录脱敏异常类型且绝不中断主会话启动。"""
        bad_screen = Mock()
        bad_screen.feed.side_effect = RuntimeError("synthetic secret-pty-payload")

        def on_launch(actor, fd):
            actor.ready.set()
            actor.direct.started.set()
            os.write(fd, "❯ ".encode("utf-8"))

        with (TemporaryDirectory() as folder,
              patch("sys.stderr", new_callable=StringIO) as err_buf,
              patch.object(tui_session, "PtyThinkingScreen", return_value=bad_screen)):
            actor, _ = self._run_actor(folder, "2.1.354", on_launch)
            actor.start({})
            self.assertTrue(actor.startup_complete.wait(3))
            self.assertFalse(actor.dead.is_set())
            self.assertEqual(bad_screen.feed.call_count, 1)
            actor.abort()
            self.assertTrue(actor.retired.wait(3))
            logged = err_buf.getvalue()
            self.assertIn("tui_pty_thinking_disabled", logged)
            self.assertIn("RuntimeError", logged)
            self.assertNotIn("secret-pty-payload", logged)
