"""验证 sender 内交互适配的输入保真边界、工具归属、增量和容量。"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from threading import Condition, Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/orchestrator"))
from tui_capacity import TuiCapacity, TuiProcessRoom
from tui_direct import DirectModel, DirectRejected, MODEL_PATHS
from tui_input_policy import InputRejection, ToolHistoryChangeDetail
from tui_message_json import MessageJSON
from tui_reconnect import ReceiptCheckpoints, digest
from tui_session import SessionDriver, _Actor, _Waiting, _completed_children, _cc_fork_scope, _install_mod, _native_model_betas, _receipt_request
from tui_messages import (
    BODY_LIMIT,
    ModelResponseError,
    SubagentAmbiguousError,
    SubagentBindingError,
    SubagentCapacityError,
    WireStep,
    encode,
    history_and_prefix_digest,
    history_digest,
    input_message,
    provider_session,
    receipt_snapshot,
    tool_receipts,
    wire_events,
)


class SessionTests(unittest.TestCase):
    """固定版结构化事件和账号内原生进程预留的回归。"""

    def test_image_paste_uses_rendered_numbers_across_history_and_redraws(self):
        """附件编号沿原 CLI 渲染，分块、历史及重绘均保持当前提示归属。@return 无。"""
        for first in (1, 2, 10):
            with self.subTest(first=first):
                actor = SimpleNamespace(media_numbers=[], media_screen=b"", marker="Flower session fixture")
                first_marker = f"[Image\x1b[10G#{first}]".encode()
                for part in (first_marker[:3], first_marker[3:10], first_marker[10:-1]):
                    self.assertFalse(_Actor._observe_image_paste(actor, part))
                self.assertTrue(_Actor._observe_image_paste(actor, first_marker[-1:]))
                self.assertEqual(_Actor._terminal_marker(actor), f"[Image #{first}] Flower session fixture")
                actor.media_screen = b""
                self.assertFalse(_Actor._observe_image_paste(actor, first_marker + b" "))
                self.assertTrue(_Actor._observe_image_paste(actor, f"[Image #{first + 1}]".encode()))
                self.assertEqual(_Actor._terminal_marker(actor),
                                 f"[Image #{first}] [Image #{first + 1}] Flower session fixture")

    def test_classifier_can_use_room_for_its_background_agent_after_parent_exit(self):
        """只借用同一账号、主体和公开会话的工具等待位置。@return 无。"""
        scope = (13, "env", 1, 4, "public")
        child = SimpleNamespace(expected=[{"name": "Bash"}], dead=Event())
        ticket = _Waiting((*scope, "classifier"), agent_summary=True, classifier=True)
        with closing(self._driver(limit=4, physical=5)) as driver:
            try:
                driver.sessions[(*scope, "child")] = child
                self.assertTrue(driver._eligible(ticket, ordinary_room=False))
                for foreign in ((13, "env", 1, 5, "public"), (13, "env", 1, 4, "other")):
                    driver.sessions.clear()
                    driver.sessions[(*foreign, "child")] = child
                    self.assertFalse(driver._eligible(ticket, ordinary_room=False))
                self.assertTrue(driver._eligible(ticket, ordinary_room=True))
            finally:
                driver.sessions.clear()

    def test_resident_budget_uses_account_concurrency_and_preserves_transport_limit(self):
        """以原始账号请求并发和管理员上限配置驻留，传输上限沿用原值。@return 无。"""
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "meminfo").write_text("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
            (root / "pids.max").write_text("512")
            def room(*, configured):
                return TuiProcessRoom(meminfo=root / "meminfo", cgroup=root, directory=root / "absent",
                                      configured=configured)
            for override, desired in (("", 10), ("7", 7)):
                with (
                    self.subTest(override=override),
                    patch.dict("os.environ", {"V3_TUI_MAX_CLI_PROCESSES": override}),
                    patch("tui_session.TuiProcessRoom", side_effect=room),
                    closing(SessionDriver({"max_reservations": 8, "request_concurrency": 4}, object())) as driver,
                ):
                    self.assertEqual(driver.capacity.snapshot().limit, desired)
                    self.assertEqual(driver.max_waiters, 7)
                    handles = [driver.prepare(self._identity(str(i)), encode(self._body())) for i in range(desired - 1)]
                    try:
                        self.assertEqual(driver.capacity.snapshot().in_use, desired - 1)
                    finally:
                        for handle in handles:
                            handle.close()
                    self.assertEqual(driver.capacity.snapshot().in_use, 0)

    def test_pressure_retires_only_confirmed_old_tool(self):
        """真实满载只收起已交付且可恢复的原组，退场前仍占位。@return 无。"""
        with closing(self._driver(limit=2)) as driver:
            first, second = (self._identity(name) for name in ("older", "active"))
            one = driver.prepare(first, encode(self._body()))
            older = self._offered(one, {"type": "tool_use", "id": "late", "name": "Read", "input": {}})
            younger = driver.prepare(second, encode(self._body()))
            older.cold_history = SimpleNamespace(native_cc=True)
            older.parked_at -= 61
            driver.direct_mode = True
            scope, group = older.identity[:5], digest(["late"])
            ticket = _Waiting((13, "env", 1, 4, "pressure"))
            with driver.lock:
                driver._relieve_pressure(_Waiting(ticket.actor_key, pressure_reclaim_secs=90))
                self.assertFalse(older.dead.is_set())
                older.receipt_lookups += 1
                driver._relieve_pressure(ticket)
                self.assertFalse(older.dead.is_set())
                older.receipt_lookups -= 1
                driver._relieve_pressure(ticket)
                self.assertTrue(older.dead.is_set())
                self.assertFalse(younger.actor.dead.is_set())
                self.assertEqual(driver.capacity.snapshot().in_use, 2)
            driver._retire(older)
            self.assertEqual(driver.capacity.snapshot().in_use, 1)
            self.assertTrue(driver.checkpoints.parked(scope, group))
            self.assertFalse(driver.receipt_group_idle(scope, group))
            self.assertTrue(driver.receipt_group_idle(scope, digest(["different-id"])))
            self.assertTrue(driver.checkpoints.submit(older.identity, older.receipt_revision, "late-body", True))
            self.assertFalse(driver.checkpoints.parked(scope, group))
            self.assertFalse(driver.checkpoints.submit(older.identity, older.receipt_revision, "late-body", True))
            younger.close()

    def test_terminal_tools_release_the_worker_but_preserve_the_receipt(self):
        """终结工具只占用短暂错误回传窗口，普通工具和原回执继续有效。@return 无。"""
        for names, child, seconds in ((["StructuredOutput"], False, 30), (["SubagentHandback"], True, 300),
                                      (["Read", "SubagentHandback"], True, 300), (["Read"], False, 300)):
            with self.subTest(names=names, child=child):
                actor = Mock()
                actor.identity = (13, "env", 1, 4, "public", "child")
                actor.reservation = {"session_id": "private", "agent_hint": "child" if child else None}
                actor.agent_offers = {}
                actor.step.reason = "tool_use"
                actor.step.blocks = [{"type": "tool_use", "id": str(i), "name": name, "input": {}}
                                     for i, name in enumerate(names)]
                actor.cold_history.native_cc = True
                with patch("tui_session.time.monotonic", return_value=100):
                    _Actor._finish_step(actor)
                self.assertIs(actor.handed_back, child and names == ["SubagentHandback"])
                self.assertEqual(actor.wait_until, 100 + seconds)
                self.assertEqual(actor.driver.checkpoints.offer.call_args.args[4], 3600)

    def test_bash_after_process_deadline_recovers_once_before_receipt_deadline(self):
        """推进实际工具驻留计时并核对 12 分钟后的单次冷续。@return 无。"""
        identity, body = self._identity("slow-bash"), self._body()
        group = {"type": "tool_use", "id": "slow", "name": "Bash", "input": {"command": "true"}}
        with closing(self._driver(limit=1)) as driver:
            started = time.time()
            handle = driver.prepare(identity, encode(body))
            with patch("tui_session.time.monotonic", return_value=100):
                actor = self._offered(handle, group)
            scope, digest_group = actor.identity[:5], digest(["slow"])
            with actor.changed, patch("tui_session.time.monotonic", return_value=399.999):
                self.assertFalse(actor._retire_expired_receipt())
            self.assertEqual(driver.receipt_group_status(scope, digest_group), "live")
            with actor.changed, patch("tui_session.time.monotonic", return_value=400):
                self.assertTrue(actor._retire_expired_receipt())
            self.assertEqual(driver.capacity.snapshot().in_use, 1)
            driver._retire(actor)
            self.assertEqual(driver.capacity.snapshot().in_use, 0)
            self.assertEqual(driver.receipt_group_status(scope, digest_group), "parked")
            raw = self._returning(body, [group], "slow")
            with patch("tui_reconnect.time.time", return_value=started + 12 * 60):
                late_identity = {**identity, "continuation_only": True,
                                 "deadline_unix_ms": int(1000 * (time.time() + 5))}
                with closing(driver.prepare(late_identity, raw)) as late:
                    self.assertEqual(late.kind, "recovered")
                    self.assertTrue(driver.checkpoints.submit(
                        late.actor.identity, late.actor.receipt_revision, late.request_digest, True,
                    ))
                with self.assertRaises(ValueError):
                    driver.prepare(late_identity, raw)

    def test_expired_process_keeps_valid_receipt_until_park_write_succeeds(self):
        """有效回执必须先落盘，过期本身不证明冷续记录存在。@return 无。"""
        identity, body = self._identity("park-retry"), self._body()
        group = {"type": "tool_use", "id": "tool", "name": "Read", "input": {}}
        with closing(self._driver(limit=1)) as driver:
            handle = driver.prepare(identity, encode(body))
            actor = self._offered(handle, group)
            actor.wait_until = time.monotonic() - 1
            with actor.changed, patch.object(actor, "_park_receipt", return_value=False):
                self.assertFalse(actor._retire_expired_receipt())
                self.assertFalse(actor.dead.is_set())
            with actor.changed:
                self.assertTrue(actor._retire_expired_receipt())
            driver._retire(actor)
            self.assertEqual(driver.capacity.snapshot().in_use, 0)

    def test_install_transfers_only_unclaimed_bash_and_reuses_original_expiry(self):
        """用原格式核对换版后第 12 分钟的迟到回填，沿用原修订并且只消费一次。@return 无。"""
        identity, body = self._identity("install-bash"), self._body()
        group = {"type": "tool_use", "id": "install", "name": "Bash", "input": {"command": "true"}}
        raw = self._returning(body, [group], "install")
        with TemporaryDirectory() as root, closing(self._driver()) as old, closing(self._driver()) as new:
            old.checkpoints = ReceiptCheckpoints(root)
            started = time.time()
            actor = self._offered(old.prepare(identity, encode(body)), group)
            original = actor.identity
            revision = actor.receipt_revision
            expiry, = old.checkpoints._connect().execute("SELECT expires FROM receipts WHERE revision=?", (revision,)).fetchone()
            old.close()
            new.checkpoints = ReceiptCheckpoints(root)
            target = {**identity, "generation": 2, "receipt_generation": 1, "continuation_only": True}
            bad = json.loads(raw)
            bad["messages"][-2]["content"][0]["input"]["command"] = "false"
            with self.assertRaises(ValueError):
                new.prepare(target, encode(bad))
            self.assertEqual(new.checkpoints.find(original)[4], revision)
            returned_at = started + 12 * 60
            target["deadline_unix_ms"] = int(1000 * (returned_at + 5))
            with patch("tui_reconnect.time.time", return_value=returned_at):
                with closing(new.prepare(target, raw)) as handoff:
                    self.assertEqual(handoff.kind, "recovered")
                    self.assertEqual(handoff.actor.receipt_revision, revision)
                    self.assertEqual(handoff.actor.identity[2], 2)
                    self.assertIsNone(new.checkpoints.find(original))
                    self.assertEqual((expiry,), new.checkpoints._connect().execute(
                        "SELECT expires FROM receipts WHERE revision=?", (revision,)).fetchone())
                    self.assertTrue(new.checkpoints.submit(handoff.actor.identity, revision, handoff.request_digest, True))
                with self.assertRaises(ValueError):
                    new.prepare(target, raw)

    def test_install_keeps_receipt_with_unknown_submission_on_the_original_binding(self):
        """已记录提交摘要的旧组继续留在原代次。@return 无。"""
        source = (13, "env", 1, 4, "unknown")
        target = (*source[:2], 2, *source[3:])
        tool = {"type": "tool_use", "id": "original", "name": "Bash", "input": {"command": "true"}}
        with TemporaryDirectory() as directory, closing(ReceiptCheckpoints(directory)) as checkpoints:
            revision = checkpoints.offer(source, "private", "original-history", [tool], 3600)
            group = digest([tool["id"]])
            submitted = digest("original-submission")
            self.assertTrue(checkpoints.submit(source, revision, submitted, False))
            self.assertFalse(checkpoints.install_waiting(source, group))
            self.assertFalse(checkpoints.move_install_waiting(source, target, revision, source, target, group))
            self.assertEqual(checkpoints.find(source)[3:5], (submitted, revision))
            self.assertIsNone(checkpoints.find(target))

    def test_parked_children_are_released_by_the_owning_notification(self):
        """完成通知匹配子任务和父派工两者；兄弟的普通工具继续驻留。@return 无。"""
        scope = (13, "env", 1, 4, "public")
        notice = ("<task-notification><task-id>child</task-id><tool-use-id>parent-tool</tool-use-id>"
                  "<status>completed</status><summary>done</summary></task-notification>")
        parent_tool = sha256(b"parent-tool").digest()
        def parked(hint, name, identifier):
            actor = Mock()
            actor.identity = (*scope, hint)
            actor.reservation = {"agent_hint": hint}
            actor.agent_offer.parent_identity = scope
            actor.agent_offer.tool_digest = parent_tool
            actor.expected = [{"type": "tool_use", "id": identifier, "name": name}]
            actor.finished, actor.parked_at, actor.wait_until, actor.claim = True, 80, 3600, None
            actor.dead = Event()
            actor.changed = Condition()
            actor.receipt_revision = "original"
            return actor

        child = parked("child", "SubagentHandback", "a")
        sibling = parked("sibling", "Read", "b")
        caller = SimpleNamespace(identity=scope, fork_origin=(sibling.identity, "original"))
        with closing(self._driver()) as driver, patch("tui_session.time.monotonic", return_value=100):
            driver.sessions.update({child.identity: child, sibling.identity: sibling})
            try:
                self.assertTrue(driver.receipt_group_idle(scope, digest(["previous"])))
                self.assertFalse(driver.receipt_group_idle(scope, digest(["a"])))
                tool = {"role": "user", "content": [{"type": "tool_result", "content": notice}]}
                self.assertEqual(_completed_children([tool]), {})
                self.assertEqual(_completed_children([{"role": "user", "content": notice},
                                                      {"role": "assistant", "content": "ok"}]), {})
                driver._release_parked(caller.identity, caller.fork_origin, {"child": b"wrong-parent"})
                child.abort.assert_not_called()
                driver._release_parked(caller.identity, caller.fork_origin, _completed_children([{"role": "user", "content": notice}]))
                child.abort.assert_called_once()
                sibling.abort.assert_not_called()
                self.assertEqual(sibling.wait_until, 400)
            finally:
                driver.sessions.clear()

    def test_subagent_questions_can_use_older_tool_groups_with_their_own_history(self):
        """连续发工具和恢复进程后，同一子代理仍能按声明找到原分支。@return 无。"""
        scope = (13, "env", 1, 4, "public", "child")
        branch = (*scope, "receipt-fork", "branch")
        with TemporaryDirectory() as folder:
            with closing(ReceiptCheckpoints(folder)) as store:
                for number in (1, 2):
                    group = [{"type": "tool_use", "id": f"tool{number}", "name": "Read", "digest": "original"}]
                    store.offer(branch, "private", f"h{number}", group, 60, agent_scope=scope)
            with closing(ReceiptCheckpoints(folder)) as store:
                self.assertEqual(store.agent_tool(scope, "h1", ["tool1"])[0], branch)
                self.assertEqual(store.agent_tool(scope, "compacted", ["tool1"], fork=True)[0], branch)
                self.assertIsNone(store.agent_tool(scope, "compacted", ["tool1"]))
                self.assertIsNone(store.agent_tool((*scope[:-1], "sibling"), "h1", ["tool1"], fork=True))
                self.assertIsNone(store.agent_tool(scope, "h1", ["unknown"], fork=True))
                old = [{"type": "tool_use", "id": "legacy", "name": "Read", "digest": "old"}]
                store.offer(scope, "private0", "h0", old, 60)
                self.assertEqual(store.agent_tool(scope, "h0", ["legacy"])[1], old)
                reused = {**old[0], "id": "tool1"}
                store.offer(scope, "private0", "h3", [reused], 60, agent_scope=scope)
                self.assertIsNone(store.agent_tool(scope, "compacted", ["tool1"], fork=True))
                self.assertEqual(store.agent_tool(scope, "h1", ["tool1"], fork=True)[0], branch)

    def test_direct_preserves_current_and_historical_cache_markers(self):
        """当前和历史文本断点按原位保留在模型业务请求。@return 无。"""
        with closing(self._driver()) as driver:
            driver.managed_oauth = driver.direct_mode = True
            identity = {**self._identity("content-plan"), "native_cold_history": True}
            request = self._body()
            marked = {"type": "text", "text": "保留明确断点", "cache_control": {"type": "ephemeral"}}
            user = {"role": "user", "content": [marked]}
            with closing(driver.prepare(identity, encode({**request, "messages": [user]}))) as handle:
                self.assertEqual(handle.direct_options["messages"], [user])
            request.pop("max_tokens")
            request["messages"][:0] = [user, {"role": "assistant", "content": "已收到"}]
            with closing(driver.prepare(identity, encode(request))) as handle:
                plan = handle.actor.cold_history
                self.assertTrue(plan.has_history_cache_markers())
                self.assertIsNone(plan.max_tokens)

    def test_direct_keeps_image_cache_markers_in_original_message_positions(self):
        """普通和官方输入的图片断点随原消息发送，工具旁追加图文保持用户归属。@return 无。"""
        source = {"type": "base64", "media_type": "image/png",
                  "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="}
        tool = {"name": "Read", "input_schema": {"type": "object"}}
        for native in (False, True):
            for marker in ({"type": "ephemeral"}, {"type": "ephemeral", "ttl": "5m"},
                           {"type": "ephemeral", "ttl": "1h"}):
                with self.subTest(native=native, marker=marker), closing(self._driver()) as driver:
                    driver.managed_oauth = driver.direct_mode = True
                    identity = {**self._identity("image-cache"), "native_cold_history": True}
                    request = {**self._body(), "tools": [tool]}
                    image = {"type": "image", "source": source, "cache_control": marker}
                    request["messages"] = [{"role": "user", "content": [image]}]
                    if native:
                        identity["input_format"] = "claude_code"
                        request.update(system=[{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                                       metadata={"user_id": json.dumps({"session_id": "410ebf12-e3f7-4f2f-8641-6ecba5db26ee",
                                                                       "account_uuid": "", "device_id": "a" * 64})})
                    call = {"type": "tool_use", "id": "owned-image", "name": "Read", "input": {}}
                    with closing(driver.prepare(identity, encode(request))) as handle:
                        self.assertEqual(handle.direct_options["messages"], request["messages"])
                        if native:
                            self._offered(handle, call)
                    if native:
                        result = {"type": "tool_result", "tool_use_id": call["id"], "content": "工具执行完成"}
                        appended = [{"role": "assistant", "content": [call]},
                                    {"role": "user", "content": [result, {"type": "text", "text": "看这张新增图"}, image]}]
                        request["messages"].extend(appended)
                        with closing(driver.prepare(identity, encode(request))) as handle:
                            self.assertEqual(handle.direct_options["messages"], request["messages"])
                            self.assertEqual(handle.kind, "continuation")
                            self.assertEqual(handle.answers[call["id"]], result)

    def test_direct_prepares_normalized_adaptive_thinking(self):
        """可原生生成的平台思考设置继续进入直发。@return 无。"""
        with closing(self._driver()) as driver:
            driver.managed_oauth = driver.direct_mode = True
            policy = {"sub2api": False, "adaptive": True, "ttl": "off"}
            identity = {**self._identity("adaptive-rewrite"), "native_cold_history": True, "body_policy": policy}
            request = {**self._body(), "model": "claude-sonnet-4-6", "thinking": {"type": "disabled"}}
            with closing(driver.prepare(identity, encode(request))) as handle:
                self.assertEqual(handle.actor.cold_history.thinking, {"type": "adaptive", "display": "updates"})

    def test_native_default_opus_keeps_tools_and_system_controls_with_forced_ttl(self):
        """默认首轮可准入，官方出站沿用原声明及消息级控制。@return 无。"""
        with closing(self._driver()) as driver:
            driver.managed_oauth = driver.direct_mode = True
            identity = {**self._identity("native-opus"), "input_format": "claude_code",
                        "body_policy": {"sub2api": False, "adaptive": False, "ttl": "1h"}}
            native_id = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
            user = {"role": "user", "content": [{"type": "text", "text": "读取验收便签"}]}
            marker = {"type": "ephemeral"}
            control = {"role": "system", "output_config": {"effort": "xhigh"},
                       "content": [{"type": "text", "text": "本轮指令", "cache_control": marker}]}
            tools = [{"name": f"Lookup_{i}", "input_schema": {"type": "object"}} for i in range(57)]
            request = {**self._body(), "model": "claude-opus-5-5", "max_tokens": 128_000,
                       "messages": [user, control], "tools": tools,
                       "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                       "metadata": {"user_id": json.dumps({"session_id": native_id,
                                                           "account_uuid": "", "device_id": "a" * 64})},
                       "safeguards": [{"type": "dangerous_tool_use", "classifier_context": {}}],
                       "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
                       "thinking": {"type": "adaptive"}, "output_config": {"effort": "xhigh"}}
            for body in (request, {**request, "messages": [user]}):
                with closing(driver.prepare(identity, encode(body))) as handle:
                    plan = handle.actor.cold_history
                    self.assertEqual((plan.history, plan.prompt, plan.effort), ([], "读取验收便签", "xhigh"))
                    options = handle.direct_options
                    self.assertEqual(options["tools"], tools)
                    self.assertEqual(options["safeguards"], request["safeguards"])
                    self.assertIn("dangerous-tool-use-2026-09-03", handle.model_betas)
                    self.assertNotIn("metadata", options)
                    self.assertEqual([row["role"] for row in options["messages"]], [row["role"] for row in body["messages"]])
                    if len(body["messages"]) == 2:
                        self.assertEqual(options["messages"][1]["content"][0]["cache_control"], {**marker, "ttl": "1h"})
            extended = {**control, "output_config": {"effort": "high", "task_budget": {"type": "tokens", "total": 128}}}
            options = {"top_p": 0.8, "top_k": 5, "service_tier": "standard_only", "tool_choice": {"type": "auto"},
                       "output_config": extended["output_config"], "tools": [{**tools[0], "defer_loading": True}],
                       "model": "claude-sonnet-5", "thinking": {"type": "adaptive"},
                       "context_management": {"edits": [{"type": "clear_tool_uses_20250919"}]}}
            with closing(driver.prepare(identity, encode({**request, **options, "messages": [user, extended]}))) as h:
                for field in options.keys() - {"model"}:
                    self.assertEqual(h.direct_options[field], options[field])
                self.assertEqual(h.direct_options["messages"][-1]["output_config"], extended["output_config"])
                self.assertEqual(h.actor.cold_history.effort, "high")

    def test_native_model_betas_allowlists_tool_and_auto_mode_betas_without_identity_leak(self):
        """2.1.354 外层工具与 Auto Mode 协议 beta 仅在客户端声明时透传，身份/认证与未知 beta 仍由内层 CLI 独立控制。@return 无。"""
        offered = ",".join([
            "claude-code-20250219",
            "oauth-2025-04-20",
            "context-1m-2025-08-07",
            "advisor-tool-2026-03-01",
            "advanced-tool-use-2025-11-20",
            "afk-mode-2026-01-31",
            "extended-cache-ttl-2025-04-11",
            "cache-diagnosis-2026-04-07",
            "message-threads-2026-08-12",
            "unknown-beta-2099-01-01",
        ])
        safeguards = [{"type": "dangerous_tool_use", "classifier_context": {}}]
        betas = _native_model_betas({"messages": [], "safeguards": safeguards}, {"anthropic-beta": offered})
        self.assertEqual(
            betas,
            [
                "context-1m-2025-08-07",
                "advisor-tool-2026-03-01",
                "advanced-tool-use-2025-11-20",
                "afk-mode-2026-01-31",
                "dangerous-tool-use-2026-09-03",
            ],
        )
        # 未声明 afk-mode / 工具 beta 时不凭空注入，仅保留 safeguards 必需的 dangerous-tool-use。
        minimal = _native_model_betas({"messages": [], "safeguards": safeguards}, {})
        self.assertEqual(minimal, ["dangerous-tool-use-2026-09-03"])
        # 未携带 safeguards 时，即使客户端头中带 dangerous-tool-use 也不误注入。
        no_safeguard = _native_model_betas(
            {"messages": []},
            {"anthropic-beta": "dangerous-tool-use-2026-09-03,advanced-tool-use-2025-11-20"},
        )
        self.assertEqual(no_safeguard, ["advanced-tool-use-2025-11-20"])

    def test_cc_fork_scope_is_bound_to_the_current_receipt_revision(self):
        """完整 CC 分叉按根选项核验，保留旧原回执的读取与提交。@return 无。"""
        key = ("account", "generation", "principal", "session")
        identity = {**self._identity("cc-fork"), "input_format": "claude_code",
                    "model_headers": {"anthropic-beta": "original"}}
        body = self._body()
        scope = _cc_fork_scope(body, identity)
        self.assertEqual(_cc_fork_scope({**body, "messages": [], "stream": False}, identity), scope)
        self.assertNotEqual(_cc_fork_scope({**body, "max_tokens": 999}, identity), scope)
        self.assertNotEqual(_cc_fork_scope(
            body, {**identity, "model_headers": {"anthropic-beta": "changed"}},
        ), scope)
        with TemporaryDirectory() as directory:
            with closing(ReceiptCheckpoints(directory)) as checkpoints:
                old = checkpoints.offer(key, "session", "history", [], 60)
                self.assertIsNone(checkpoints.cc_fork_scope(key, old))
                self.assertTrue(checkpoints.submit(key, old, "回执摘要", recovered=False))
                revision = checkpoints.offer(key, "session", "history", [], 60, cc_fork_scope=scope)
            with closing(ReceiptCheckpoints(directory)) as checkpoints:
                self.assertEqual(checkpoints.cc_fork_scope(key, revision), scope)
                self.assertIsNone(checkpoints.cc_fork_scope(key, old))
                self.assertIsNone(checkpoints.cc_fork_scope((*key, "other"), revision))
                self.assertIsNone(checkpoints.find(key)[5])
                next_revision = checkpoints.offer(key, "session", "history", [], 60)
                self.assertIsNone(checkpoints.cc_fork_scope(key, next_revision))
                self.assertIsNone(checkpoints.cc_fork_scope(key, revision))
                self.assertTrue(checkpoints.submit(key, next_revision, "下一回执摘要", recovered=True))

    def test_receipt_digest_uses_the_frozen_ttl_and_preserves_old_default(self):
        """原生重交只沿根轮归一 TTL，兼容旧存储的摘要。@return 无。"""
        body = self._body()
        default = self._identity("frozen-ttl")
        forced = {**default, "body_policy": {"sub2api": False, "ttl": "5m", "adaptive": False}}
        self.assertEqual(_receipt_request(body, default, cache_ttl="5m"), _receipt_request(body, forced))
        self.assertEqual(_receipt_request(body, forced, cache_ttl="off"), _receipt_request(body, default))
        self.assertNotEqual(_receipt_request(body, forced), _receipt_request(body, default))
        changed = {**forced, "body_policy": {**forced["body_policy"], "adaptive": True}}
        self.assertNotEqual(_receipt_request(body, changed, cache_ttl="off"), _receipt_request(body, default))

    def test_equivalent_auto_receipt_uses_original_claimed_digest(self):
        """三种 auto 表示接续旧认领摘要，保留其它字段比较。@return 无。"""
        omitted = {**self._body(), "tools": [{"name": "LookupNote"}]}
        bare = {**omitted, "tool_choice": {"type": "auto"}}
        explicit = {**omitted, "tool_choice": {"type": "auto", "disable_parallel_tool_use": False}}
        identity = self._identity("auto-choice")
        shapes = (omitted, bare, explicit)
        stored = [digest([body, {}, None, None]) for body in shapes]
        for body in shapes:
            self.assertEqual(_receipt_request(body, identity), stored[1])
            for previous in stored:
                self.assertEqual(_receipt_request(body, identity, previous=previous), previous)
        for changed in ({**omitted, "stream": False}, {**omitted, "tools": []}, {**omitted, "tool_choice": None},
                        {**omitted, "tool_choice": {"type": "auto", "disable_parallel_tool_use": 0}},
                        {**omitted, "tool_choice": {"type": "auto", "disable_parallel_tool_use": True}}):
            with self.subTest(changed=changed):
                self.assertNotIn(_receipt_request(changed, identity, previous=stored[0]), stored)
        with TemporaryDirectory() as directory:
            key = ("auto-choice", "session-1")
            with closing(ReceiptCheckpoints(directory)) as checkpoints:
                revision = checkpoints.offer(key, "session-1", "history", [], 60)
                self.assertTrue(checkpoints.submit(key, revision, stored[0], recovered=False))
            with closing(ReceiptCheckpoints(directory)) as checkpoints:
                previous = checkpoints.find(key)[3]
                self.assertTrue(checkpoints.submit(
                    key, revision, _receipt_request(explicit, identity, previous=previous), recovered=True,
                ))

    def test_custom_tool_receipt_keeps_the_old_claim_and_rejects_real_changes(self):
        """新旧摘要支持等价类型，工具表与条件消费继续绑定原回执。@return 无。"""
        tool = {"name": "LookupNote", "input_schema": {"type": "object", "additionalProperties": False}}
        other = {**tool, "name": "SetTag"}
        original = {**self._body(), "tools": [{**tool, "type": "custom"}, other]}
        switched = {**original, "tools": [tool, {**other, "type": "custom"}]}
        identity = self._identity("custom-tool")
        old = digest([{**original, "tool_choice": {"type": "auto"}}, {}, None, None])
        self.assertEqual(_receipt_request(original, identity), _receipt_request(switched, identity))
        self.assertEqual(_receipt_request(switched, identity, previous=old), old)
        for changed in (
            [*reversed(switched["tools"])],
            [{**tool, "type": None}, other],
            [{**tool, "type": "text_editor_20250728"}, other],
            [{**tool, "input_schema": {**tool["input_schema"], "additionalProperties": 0}}, other],
        ):
            with self.subTest(changed=changed):
                self.assertNotEqual(_receipt_request({**switched, "tools": changed}, identity, previous=old), old)
        with TemporaryDirectory() as directory, closing(ReceiptCheckpoints(directory)) as checkpoints:
            key = ("custom-tool", "session-1")
            revision = checkpoints.offer(key, "session-1", "history", [], 60)
            self.assertTrue(checkpoints.submit(key, revision, old, recovered=False))
            restored = _receipt_request(switched, identity, previous=checkpoints.find(key)[3])
            self.assertTrue(checkpoints.submit(key, revision, restored, recovered=True))
            self.assertFalse(checkpoints.submit(key, revision, restored, recovered=True))

    def test_protocol_headers_use_current_sdk_and_reject_unsupported_beta(self):
        """普通 API 校验同轮原生能力，协议值按准入结果覆盖默认值。@return 无。"""
        identity = {
            **self._identity("header-test"), "model_header_policy": 1,
            "model_headers": {"accept": "text/plain", "anthropic-beta": "sdk-a"},
        }
        sdk = {"Accept": "application/json", "anthropic-beta": "sdk-a,sdk-b",
               "X-Stainless-OS": "sdk-os", "Authorization": "synthetic"}
        with closing(self._driver(1)) as driver, closing(driver.prepare(identity, encode(self._body()))) as handle:
            self.assertEqual(handle.actor._protocol_headers(sdk, handle), {
                "accept": "text/plain", "anthropic-beta": "sdk-a,sdk-b", "x-stainless-os": "sdk-os",
            })
            handle.model_headers["anthropic-beta"] = "extra"
            actor = handle.actor
            actor.step = SimpleNamespace(native=("turn", 1), claimed=False)
            driver.launcher = SimpleNamespace(local_model_response=Mock())
            with patch.object(actor, "_main_request", return_value=True), self.assertRaises(ModelResponseError) as caught:
                actor.serve_model(SimpleNamespace(headers=sdk), {})
            self.assertEqual(caught.exception.status, 422)
            self.assertEqual(caught.exception.source, "tui_cli_input_guard")
            self.assertEqual(json.loads(caught.exception.private_body)["error"]["code"], "unsupported_parameter")
            self.assertFalse(actor.step.claimed)
            driver.launcher.local_model_response.assert_not_called()

    def test_managed_model_callback_rejects_without_claiming(self):
        """已绑定的受管账号仍不可用旧回环认领模型。@return 无。"""
        with closing(self._driver()) as driver, closing(driver.prepare(self._identity("native-send"),
                                                                      encode(self._body()))) as handle:
            driver.managed_oauth = True
            actor = handle.actor
            with patch.object(actor, "_claim_model") as claim:
                http = Mock(headers={"Authorization": "Bearer synthetic-local-token"})
                actor.serve_model(http, self._body())
                http.send_error.assert_called_once_with(403)
                claim.assert_not_called()
                self.assertIsNone(handle.body_source)

    def test_cli_generation_plan_mismatch_is_local_before_model_submission(self):
        """思考显示、固定预算、输出上限或强度不符时保留本地校验来源。@return 无。"""
        adaptive = {"type": "adaptive", "display": "updates"}
        fixed = {"type": "enabled", "budget_tokens": 1024, "display": "updates"}
        for name, requested, actual in (
            ("display", {"thinking": adaptive}, {"thinking": {**adaptive, "display": "summarized"}}),
            ("thinking_budget", {"thinking": fixed}, {"thinking": {**fixed, "budget_tokens": 1025}}),
            ("max_tokens", {"thinking": fixed}, {"max_tokens": 4095}),
            ("effort", {"output_config": {"effort": "high"}}, {"output_config": {"effort": "low"}}),
        ):
            with self.subTest(name=name), closing(self._driver()) as driver:
                driver.managed_oauth = True
                identity = {**self._identity("generation-guard"), "native_cold_history": True}
                body = {**self._body(), "model": "claude-sonnet-4-6", "max_tokens": 4096, **requested}
                with closing(driver.prepare(identity, encode(body))) as handle:
                    actor = handle.actor
                    self.assertIsNotNone(actor.cold_history)
                    actor.step = SimpleNamespace(native=("turn", 1), native_model=body["model"], claimed=False)
                    driver.launcher = SimpleNamespace(local_model_response=Mock())
                    marker = "<system-reminder>\nprompt.submit hook additional context: " + actor.guard_text
                    native = {**body, **actual, "messages": [
                        {"role": "user", "content": [{"type": "text", "text": marker + "\n</system-reminder>"}]},
                    ]}
                    with self.assertRaises(ModelResponseError) as caught:
                        actor._claim_model({}, native, native_raw=encode(native))
                    self.assertEqual(caught.exception.status, 422)
                    self.assertEqual(caught.exception.source, "tui_cli_input_guard")
                    self.assertEqual(json.loads(caught.exception.private_body)["error"]["code"], "unsupported_parameter")
                    self.assertFalse(actor.step.claimed)
                    driver.launcher.local_model_response.assert_not_called()

    def test_cli_tool_preservation_guards_are_local_before_model_submission(self):
        """工具选择或历史保真检查失败时标明本地来源。@return 无。"""
        for name in (
            "matches_tool_choice",
            "matches_history_tool_images",
            "matches_history_empty_tool_results",
            "matches_history_tool_text_blocks",
            "matches_recovered_signatures",
        ):
            with self.subTest(name=name), closing(self._driver()) as driver:
                driver.managed_oauth = True
                identity = {**self._identity("tool-preservation-guard"), "native_cold_history": True}
                body = {**self._body(), "model": "claude-sonnet-4-6"}
                with closing(driver.prepare(identity, encode(body))) as handle:
                    actor = handle.actor
                    self.assertIsNotNone(actor.cold_history)
                    actor.step = SimpleNamespace(native=("turn", 1), native_model=body["model"], claimed=False)
                    driver.launcher = SimpleNamespace(local_model_response=Mock())
                    with (
                        patch.object(actor, "_main_request", return_value=True),
                        patch.object(type(actor.cold_history), name, return_value=False) as guard,
                        self.assertRaises(ModelResponseError) as caught,
                    ):
                        actor._claim_model({}, body, native_raw=encode(body))
                    guard.assert_called_once_with(body)
                    self.assertEqual((caught.exception.status, caught.exception.source), (422, "tui_cli_input_guard"))
                    self.assertEqual(json.loads(caught.exception.private_body)["error"]["code"], "unsupported_parameter")
                    self.assertFalse(actor.step.claimed)
                    driver.launcher.local_model_response.assert_not_called()

    def test_non_stream_accept_uses_sdk_for_upstream_sse(self):
        """公开非流式请求向模型取流时使用同轮 SDK 的 Accept。@return 无。"""
        for explicit in (False, None):
            with self.subTest(stream=explicit), closing(self._driver(1)) as driver:
                body = self._body()
                if explicit is None:
                    del body["stream"]
                else:
                    body["stream"] = explicit
                identity = {**self._identity("accept-json"), "model_header_policy": 1,
                            "model_headers": {"accept": "application/json;q=0.9"}}
                with closing(driver.prepare(identity, encode(body))) as handle:
                    self.assertFalse(handle.stream)
                    self.assertIs(json.loads(handle.raw)["stream"], True)
                    self.assertEqual(handle.actor._protocol_headers({"Accept": "application/json"}, handle),
                                     {"accept": "application/json"})
                    self.assertNotIn("accept", handle.actor._protocol_headers({}, handle))

    def test_provider_session_rewrites_only_user_id_and_session_header(self):
        """发送副本保留缓存前缀、工具 ID、原始字节及其他元数据。@return 无。"""
        original = "a1234567-1234-4123-8123-123456789abc"
        target = "b1234567-1234-4123-8123-123456789abc"
        identity = encode({"session_id": original, "device_id": "合成", "extra": 1})
        body = (
            b' { "metadata" : { "trace": 23, "user\\u005fid" : '
            + encode(identity.decode())
            + b' }, "tools": [ {"name": "Read","cache_control": {"ttl":"1h"}} ],'
            + b' "messages": [{"role":"assistant","content":[{"type":"tool_use",'
            + b'"id":"original-tool-id","name":"Read","input":{"file_path":"local"}}]}] }\n'
        )
        mapped, headers = provider_session(body, {"anthropic-beta": "example"}, original, target)
        self.assertEqual(mapped, body.replace(original.encode(), target.encode()))
        self.assertEqual(headers, {"anthropic-beta": "example", "x-claude-code-session-id": target})
        self.assertEqual(provider_session(body, {}, original, None), (body, {}))
        self.assertEqual(provider_session(body, {}, original, original),
                         (body, {"x-claude-code-session-id": original}))
        header_only = b'{"system":"metadata","messages": []}'
        self.assertEqual(provider_session(header_only, {}, original, target),
                         (header_only, {"x-claude-code-session-id": target}))
        with self.assertRaisesRegex(ValueError, "预留会话"):
            provider_session(body, {}, target, original)
        with self.assertRaises(ValueError):
            provider_session(body, {}, original, "arbitrary")

    @staticmethod
    def _body():
        return {
            "model": "chosen",
            "max_tokens": 128,
            "stream": True,
            "messages": [{"role": "user", "content": "你好"}],
        }

    @staticmethod
    def _identity(session):
        return {
            "account_id": 1,
            "environment_id": "e",
            "generation": 1,
            "principal_id": 9,
            "session_id": session,
            "continuation_only": False,
            "deadline_unix_ms": int(1000 * (time.time() + 5)),
        }

    def test_restore_original_receipt_after_source_restart(self):
        """持久依据绑定原身份、参数和结果，恢复进程沿用原子代理工作区。@return 无。"""
        identity = self._identity("external")
        body = self._body()
        group = [{"type": "tool_use", "id": "tool_a", "name": "Bash", "input": {"command": "true"}}]
        raw = self._returning(body, group, "tool_a")
        child = {**identity, "agent_hint": "child", "continuation_only": True}
        key = (1, "e", 1, 9, "external", "child")
        with TemporaryDirectory() as root, closing(self._driver()) as first:
            first.checkpoints = ReceiptCheckpoints(root)
            # 建立与真实子代理相同的身份、原声明和已接收的工具结果，再模拟进程退出。
            with closing(first.prepare(identity, encode(body))) as initial:
                actor = initial.actor
                first.sessions.pop(actor.identity)
                actor.identity = key
                actor.reservation = {**identity, "session_id": "gateway-tools-private-child"}
                first.sessions[key] = actor
                self._offered(initial, *group)
            with closing(first.prepare(child, raw)) as live:
                self.assertEqual(live.kind, "continuation")
                live.send({"account_token": "fixture"})
            first.close()
            with closing(self._driver()) as restarted:
                restarted.checkpoints = ReceiptCheckpoints(root)
                for other in ({**child, "principal_id": 10}, {**child, "agent_hint": "sibling"},
                              {**child, "generation": 2}):
                    with self.assertRaises(ValueError):
                        restarted.prepare(other, raw)
                changed = json.loads(raw)
                changed["messages"][-1]["content"][0]["content"] = "different"
                with self.assertRaises(ValueError):
                    restarted.prepare(child, encode(changed))
                with self.assertRaises(ValueError):
                    restarted.prepare(child, self._returning({**body, "max_tokens": 256}, group, "tool_a"))
                with closing(restarted.prepare(child, raw)) as restored:
                    self.assertEqual(restored.kind, "recovered")
                    self.assertEqual(restored.actor.reservation["session_id"], "gateway-tools-private-child")
                    self.assertEqual(restored.answers["tool_a"]["content"], "合成回执")
                    with self.assertRaises(ValueError):
                        restarted.prepare(child, raw)
                    self.assertTrue(restarted.checkpoints.submit(
                        key, restored.actor.receipt_revision, restored.request_digest, True
                    ))
                with self.assertRaises(ValueError):
                    restarted.prepare(child, raw)

    def test_restore_native_receipt_reconstructs_original_root_policy_and_tool_names(self):
        """恢复只接受同一根轮配置，保留本轮回执内容及原生工具名。@return 无。"""
        identity = {**self._identity("external-native"), "native_cold_history": True}
        tool = {"name": "LookupNote", "input_schema": {"type": "object"}}
        body = {**self._body(), "system": "原轮指令", "tools": [tool]}
        group = [{"type": "tool_use", "id": "tool_native", "name": tool["name"], "input": {}}]
        returned = json.loads(self._returning(body, group, "tool_native"))
        text_result = [{"type": "text", "text": "合成回执"}]
        returned["messages"][-1]["content"][0]["content"] = text_result
        with TemporaryDirectory() as root, closing(self._driver()) as first:
            first.managed_oauth = True
            first.checkpoints = ReceiptCheckpoints(root)
            with closing(first.prepare(identity, encode(body))) as initial:
                plan = initial.actor.cold_history
                self.assertIsNotNone(plan)
                self._offered(initial, *group)
            first.close()
            continuation = {**identity, "continuation_only": True, "client_system_prompt_policy": "user_reminder"}
            with closing(self._driver()) as restarted:
                restarted.managed_oauth = True
                restarted.checkpoints = ReceiptCheckpoints(root)
                with self.assertRaisesRegex(ValueError, "unsupported_parameter"):
                    restarted.prepare(continuation, encode({**returned, "system": "替换已冻结的指令"}))
                with closing(restarted.prepare(continuation, encode(returned))) as handle:
                    self.assertEqual(handle.kind, "recovered")
                    self.assertEqual(handle.actor.cold_history, plan)
                    recovered = handle.actor.recovery_history
                    self.assertEqual(recovered.history[-2]["content"][0]["name"], "mcp__flower__LookupNote")
                    self.assertEqual(recovered.history[-1]["content"][0]["content"], text_result)
                    self.assertEqual(recovered.system_argument(), ("--append-system-prompt-file", "原轮指令"))

    def test_new_tool_immediately_revokes_old_recovery(self):
        """只有工具首帧且缺少源端中断证明时保留原防重。@return 无。"""
        body, identity = self._body(), self._identity("tool-start")
        group = [{"type": "tool_use", "id": "first", "name": "Bash", "input": {}}]
        with closing(self._driver()) as driver:
            first = driver.prepare(identity, encode(body))
            actor = self._offered(first, *group)
            step = WireStep([{"name": "Bash"}])
            step.observe({"type": "message_start", "message": {}})
            actor._observe(step, {"type": "content_block_start", "index": 0, "content_block":
                                  {"type": "tool_use", "name": "Bash", "id": "second", "input": {}}})
            actor.abort()
            driver._retire(actor)
            with self.assertRaisesRegex(ValueError, "outstanding_tool"):
                driver.prepare(identity, self._returning(body, group, "first"))

    def test_interrupted_tool_recovery_uses_one_persisted_original_receipt(self):
        """核对原样重试、CC 降额回退、工具执行边界和单次模型许可。@return 无。"""
        session = "1bdbeaef-24d6-4575-b003-7b2331a4c067"
        identity = {**self._identity(session), "input_format": "claude_code"}
        tools = [{"name": "Bash", "input_schema": {"type": "object"}}]
        body = {
            **self._body(), "max_tokens": 128000, "tools": tools,
            "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli;"}],
            "metadata": {"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})},
        }
        group = [{"type": "tool_use", "id": "first", "name": "Bash", "input": {}}]
        start = {"type": "content_block_start", "index": 0,
                 "content_block": {**group[0], "id": "second"}}
        delta = {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "input_json_delta", "partial_json": '{"command":'}}
        stop = {"type": "content_block_stop", "index": 0}
        receipt = json.loads(self._returning(body, group, "first"))
        fallback = {**receipt, "stream": False, "max_tokens": 64000}
        altered = json.loads(encode(fallback))
        altered["messages"][-1]["content"][0]["content"] = "不同的结果"
        for case, tail, eligible in (
            ("首帧", [], True),
            ("半段参数", [delta], True),
            ("工具闭合", [stop], False),
            ("并行组中一项闭合", [
                {**start, "index": 1, "content_block": {**start["content_block"], "id": "parallel"}},
                stop,
            ], False),
            ("服务端工具", [
                {**start, "index": 1, "content_block": {"type": "server_tool_use"}},
            ], False),
            ("已带实参", [], False),
            ("维护取消", [delta], False),
            ("增量顺序无效", [{**delta, "index": 1}], False),
        ):
            with self.subTest(case=case), TemporaryDirectory() as storage:
                with closing(self._driver()) as driver, ThreadPoolExecutor(max_workers=1) as pool:
                    driver.checkpoints = ReceiptCheckpoints(storage)
                    actor = self._offered(driver.prepare(identity, encode(body)), *group)
                    previous = actor.step
                    with closing(driver.prepare(identity, encode(receipt))) as live:
                        output = pool.submit(list, live.send({}))
                        try:
                            with actor.changed:
                                self.assertTrue(actor.changed.wait_for(lambda: actor.step is not previous, 2))
                                actor._claim_model_step(actor.step)
                            first_frame = start if case != "已带实参" else {
                                **start, "content_block": {**start["content_block"], "input": {"command": "true"}},
                            }
                            frames = [{"type": "message_start", "message": {"content": []}}, first_frame, *tail]
                            wire = BytesIO(b"".join(b"data: " + encode(event) + b"\n\n" for event in frames))
                            with closing(actor._model_events(actor.step, wire)) as events:
                                if case == "维护取消":
                                    for _ in frames:
                                        next(events)
                                else:
                                    with self.assertRaises(ValueError):
                                        list(events)
                        finally:
                            actor.abort()
                        with self.assertRaises(ModelResponseError) as interrupted:
                            output.result(2)
                        self.assertFalse(interrupted.exception.before_send)
                    self.assertTrue(actor.retired.is_set())
                with closing(self._driver()) as restarted:
                    restarted.checkpoints = ReceiptCheckpoints(storage)
                    if not eligible:
                        with self.assertRaisesRegex(ValueError, "outstanding_tool"):
                            restarted.prepare(identity, encode(receipt))
                        continue
                    for changed in (altered, {**fallback, "max_tokens": 128001}, {**fallback, "model": "other"},
                                    {**fallback, "temperature": 0.1}, {**fallback, "stream": True}):
                        with self.assertRaisesRegex(ValueError, "与重试不符"):
                            restarted.prepare(identity, encode(changed))
                    for changed_identity in ({"account_id": 2}, {"principal_id": 10}, {"generation": 2},
                                             {"session_id": "other"}, {"agent_hint": "other"}):
                        with self.assertRaisesRegex(ValueError, "unrecoverable_tool"):
                            restarted.prepare({**identity, **changed_identity}, encode(receipt))
                    with closing(restarted.prepare(identity, encode(receipt))) as original:
                        self.assertEqual(original.kind, "recovered")
                    with closing(restarted.prepare(identity, encode(fallback))) as recovered:
                        self.assertEqual(recovered.kind, "recovered")
                        self.assertFalse(recovered.stream)
                        self.assertEqual(recovered.actor.settings["max_tokens"], 64000)
                        self.assertEqual(recovered.answers["first"]["content"], "合成回执")
                        recovered.send({})
                        with recovered.actor.changed:
                            recovered.actor._claim_model_step(WireStep(tools))
                        # 替代轮的工具再次中断时，旧修订已经完成认领。
                        restarted.checkpoints.new_tool(actor.identity, recovered.actor.receipt_revision)
                    for retry in (receipt, fallback):
                        with self.assertRaisesRegex(ValueError, "recovery_used"):
                            restarted.prepare(identity, encode(retry))

    def test_direct_tool_timeout_recovers_only_before_public_execution_boundary(self):
        """原生已闭合和公开半截分别对账，超时后共享原修订的一次恢复许可。@return 无。"""
        group = [{"type": "tool_use", "id": "first", "name": "Bash", "input": {}}]
        for case, eligible in (("partial", True), ("native_closed", True), ("public_closed", False),
                               ("cancelled", True), ("fragment", True), ("relay_timeout", True), ("http_502", True),
                               ("client_cancelled", False), ("foreign_pid", False), ("server_tool", False),
                               ("protected", False), ("process_live", False)):
            for stream in (True, False):
                with self.subTest(case=case, stream=stream), TemporaryDirectory() as folder:
                    identity = self._identity("timeout-" + case)
                    body = {**self._body(), "stream": stream,
                            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}]}
                    returned = self._returning(body, group, "first")
                    with closing(self._driver()) as driver, ThreadPoolExecutor(max_workers=1) as pool:
                        driver.checkpoints = ReceiptCheckpoints(folder)
                        actor = self._offered(driver.prepare(identity, encode(body)), *group)
                        previous = actor.step
                        with closing(driver.prepare(identity, returned)) as live:
                            output = pool.submit(list, live.send({}))
                            with actor.changed:
                                self.assertTrue(actor.changed.wait_for(lambda: actor.step is not previous, 2))
                                step = actor.step
                                step.native, step.native_model = ("turn", 1), "chosen"
                                actor._claim_model_step(step)
                                actor.oauth_file = True
                                actor.process = SimpleNamespace(pid=25, poll=lambda: None if case == "process_live" else 0)
                                direct = actor.direct = DirectModel(actor)
                                direct.started.set()
                                direct.step, direct.http_ok, direct.read_opening = step, True, True
                                direct.request_id = "req_current"
                                direct.opening_path = Path(folder) / "flower-agent-opening.json"
                            scope = {"turn": "turn", "step": 1}
                            direct.observe({**scope, "chunk": {"kind": "tool", "index": 0,
                                                              "id": "second", "name": "Bash"}})
                            direct.observe({**scope, "chunk": {"kind": "input", "index": 0, "json": "{}"}})
                            if case in ("native_closed", "public_closed"):
                                close = {"type": "content_block_stop", "index": 0}
                                if case == "native_closed":
                                    actor._observe(step, close)
                                else:
                                    direct.projection._emit(close)
                            if case == "protected":
                                with self.assertRaises(ValueError):
                                    actor._observe(step, {"type": "content_block_stop", "index": 2})
                            proof = Path(folder) / "flower-tool-progress.json"
                            proof.write_text(json.dumps({"pid": 26 if case == "foreign_pid" else 25,
                                "request": "req_current", "blocked": case == "server_tool",
                                "recoverable": case not in ("fragment", "relay_timeout", "http_502", "server_tool",
                                                            "client_cancelled"),
                                "interrupted": case == "fragment"}))
                            proof.chmod(0o600)
                            if case in ("cancelled", "client_cancelled"):
                                actor.abort()
                            elif case == "fragment":
                                actor.abort(RuntimeError("合成半帧断流"), stage="/failed")
                            elif case == "http_502":
                                actor.abort(ModelResponseError(502, b"", source="managed_oauth_http"))
                            else:
                                actor.abort(TimeoutError("合成流超时"), stage="stream_wait")
                            with self.assertRaises(ModelResponseError):
                                output.result(2)
                        self.assertTrue(actor.retired.is_set())
                    with closing(self._driver()) as restarted:
                        restarted.checkpoints = ReceiptCheckpoints(folder)
                        if eligible or case == "public_closed" and not stream:
                            with closing(restarted.prepare(identity, returned)) as recovered:
                                self.assertEqual(recovered.kind, "recovered")
                                self.assertEqual(recovered.answers["first"]["content"], "合成回执")
                                recovered.send({})
                                with recovered.actor.changed:
                                    recovered.actor._claim_model_step(WireStep([]))
                            with self.assertRaisesRegex(ValueError, "recovery_used"):
                                restarted.prepare(identity, returned)
                        else:
                            with self.assertRaisesRegex(ValueError, "outstanding_tool"):
                                restarted.prepare(identity, returned)

    def test_consumed_recovery_survives_next_tool_offer_and_source_restart(self):
        """新组推进后仍能识别原修订的迟到重试，独立修订保持独立。@return 无。"""
        key = (1, "env", 1, 9, "session", "child")
        with TemporaryDirectory() as folder:
            with closing(ReceiptCheckpoints(folder)) as first:
                revision = first.offer(key, "child-workspace", "history", [], 60)
                self.assertTrue(first.submit(key, revision, "original", False))
                first.new_tool(key, revision)
                self.assertTrue(first.mark_interrupted_tool(key, revision, "original", 128000))
                self.assertIsNone(first.consumed_recovery(key, revision))
                self.assertTrue(first.submit(key, revision, "original", True))
                next_revision = first.offer(key, "child-workspace", "next-history", [], 60)
                self.assertEqual(first.consumed_recovery(key, revision), ("original", 128000))
                self.assertIsNone(first.consumed_recovery(key, next_revision))
            with closing(ReceiptCheckpoints(folder)) as restarted:
                self.assertEqual(restarted.consumed_recovery(key, revision), ("original", 128000))
                self.assertIsNone(restarted.consumed_recovery((*key[:-1], "sibling"), revision))

    def test_interrupted_tool_recovery_claim_is_shared_by_source_connections(self):
        """不同来源各自预检成功后，只有一个连接能提交同一修订。@return 无。"""
        key = (1, "env", 1, 9, "session", "child")
        with TemporaryDirectory() as storage, closing(ReceiptCheckpoints(storage)) as first:
            revision = first.offer(key, "private-child", "history", [], 60)
            self.assertTrue(first.submit(key, revision, "request", False))
            first.new_tool(key, revision)
            self.assertTrue(first.mark_interrupted_tool(key, revision, "request", 128000))
            with closing(ReceiptCheckpoints(storage)) as second, ThreadPoolExecutor(max_workers=2) as pool:
                sources = [first, second]
                for source in sources:
                    self.assertTrue(source.submit(key, revision, "request", False, recovery_preflight=True))
                pending = [pool.submit(source.submit, key, revision, "request", True) for source in sources]
                self.assertEqual(sorted(result.result(2) for result in pending), [False, True])
            with self.assertRaisesRegex(ValueError, "recovery_used"):
                first.find(key)

    def test_mod_install_preserves_private_directory_mode(self):
        """即使镜像安装目录为 0755，也严格保留每次原生启动所需的私有目录模式。@return 无。"""
        with TemporaryDirectory() as root:
            parent = Path(root)
            source, private = parent / "package", parent / "session"
            source.mkdir()
            source.chmod(0o755)
            private.mkdir(mode=0o700)
            for name in ("hooks", ".claude-plugin"):
                (source / name).mkdir()
                (source / name / "example").write_text("fixture")
            _install_mod(source, private)
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            _install_mod(source, private)
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            self.assertEqual((private / "hooks/example").read_text(), "fixture")

    def test_frozen_fields_and_format_are_decided_per_public_request(self):
        """完整冻结系统分块、工具、缓存位置与模型选项；非流式仅调整内部取流方式。@return 无。"""
        body = {
            **self._body(),
            "system": [
                {"type":"text","text":"You are Claude Code, Anthropic's official CLI for Claude."},
                {
                    "type": "text",
                    "text": "α",
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                }
            ],
            "metadata": {"user_id": json.dumps({"device_id":"0"*64,"account_uuid":"",
                "session_id":"00000000-0000-0000-0000-000000000001"}), "extra": "客户附加信息"},
            "output_config": {
                "effort": "high",
                "format": {"type": "json_schema", "schema": {"type": "object"}},
            },
            "thinking": {"type": "adaptive"},
            "temperature": 0.75,
            "safeguards": [{"type": "dangerous_tool_use"}],
            "tools": [
                {
                    "name": n,
                    "description": "自定义",
                    "input_schema": {
                        "type": "object",
                        "properties": {"proxy_url": {"type": "string"}},
                    },
                }
                for n in ("Read", "Novel")
            ],
        }
        raw = json.dumps(body, indent=2, ensure_ascii=False).encode()
        parsed, stream, wire = input_message(raw, native=True)
        self.assertEqual((parsed, stream, wire), (body, True, raw))
        body.pop("stream")
        parsed, stream, wire = input_message(encode(body), native=True)
        self.assertFalse(stream)
        self.assertEqual(json.loads(wire), {**body, "stream": True})
        body["future_native_extension"] = {"nested": "合法"}
        with self.assertRaises(ValueError):
            input_message(encode(body))
        self.assertEqual(input_message(encode(body), native=True)[0], body)

    def test_missing_and_finite_output_budget_follow_native_input(self):
        """保留缺省及有限数值预算；不把非数字交给 CLI 环境。@return 无。"""
        body = self._body()
        del body["max_tokens"]
        self.assertNotIn("max_tokens", json.loads(input_message(encode(body))[2]))
        for value in (0, 2.5, 12000):
            sample = encode({**body, "max_tokens": value})
            self.assertEqual(input_message(sample)[2], sample)
        for value in (True, "1", None):
            with self.assertRaises(ValueError):
                input_message(encode({**body, "max_tokens": value}))

    def test_control_fields_never_configure_the_account(self):
        """入站原生或通用 JSON 不能指定提供方、账号凭据、程序或分发头。@return 无。"""
        for key in (
            "extra_headers",
            "extra_body",
            "headers",
            "proxy_url",
            "api_key",
            "oauth_token",
            "claude_binary",
            "workdir",
            "local_bearer",
            "base_url",
        ):
            for native in (True, False):
                with (
                    self.subTest(key=key, native=native),
                    self.assertRaises(ValueError),
                ):
                    input_message(
                        encode({**self._body(), key: "不可信"}), native=native
                    )
        body = {**self._body(), "settings": {}, "env": {"TRACE": "disabled"}}
        self.assertEqual(
            json.loads(input_message(encode(body), native=True)[2]), self._body()
        )
        with closing(self._driver()) as driver:
            with self.assertRaises(ValueError):
                driver.prepare(
                    self._identity("x"), encode({**self._body(), "stream": "yes"})
                )
            self.assertTrue(driver.idle())

    @staticmethod
    def _driver(limit=1, *, physical=None):
        return SessionDriver(
            {"max_reservations": 2 * limit},
            object(),
            TuiCapacity(
                limit if physical is None else physical,
                budget_bytes=10,
                fixed_reserve_bytes=0,
                per_process_reserve_bytes=1,
                max_waiters=2 * limit - 1,
            ),
        )

    @staticmethod
    def _offered(handle, *group):
        actor = handle.actor
        stage = WireStep([{"name": b["name"]} for b in group if b["type"] == "tool_use"])
        stage.observe({"type": "message_start", "message": {}})
        for index, block in enumerate(group):
            stage.observe({"type": "content_block_start", "index": index, "content_block": block})
            actor._observe(stage, {"type": "content_block_stop", "index": index})
        with actor.changed:
            actor.history = handle.history
            actor.step = SimpleNamespace(
                final=[b"finished"], stopped=True, reason="tool_use", blocks=list(group),
                response_model=stage.response_model, tool_ids=stage.tool_ids,
            )
            actor._finish_step()
            actor.frame_batch = []
            handle.sent = handle.completed = True
        handle.close()
        return actor

    @staticmethod
    def _agent(tool_id, prompt):
        return {
            "type": "tool_use",
            "id": tool_id,
            "name": "Agent",
            "input": {"prompt": prompt},
        }

    def test_exact_receipt_exit_while_other_session_waits(self):
        """同一账号仍为 B 等工具时，已退出的 A 可以获得独立证明。@return 无。"""
        driver = self._driver(limit=2)
        primary, peer = (1, "environment", 2, 3, "first"), (1, "environment", 2, 3, "second")
        driver.sessions[peer] = object()
        self.assertFalse(driver.idle())
        self.assertTrue(driver.receipt_idle(primary))
        self.assertFalse(driver.receipt_idle(peer))
        driver.sessions[(*primary, "active-agent")] = object()
        self.assertFalse(driver.receipt_idle(primary))
        del driver.sessions[(*primary, "active-agent")]
        driver.waiters.append(SimpleNamespace(actor_key=primary))
        self.assertFalse(driver.receipt_idle(primary))

    def test_agent_only_resident_slot_can_bypass_a_waiting_ordinary_request(self):
        """C1 仅给真正在等的父子多留一个过程，普通队列仍可取消。@return 无。"""
        parent = self._body()
        child = {**parent, "messages": [{"role": "user", "content": "child"}]}
        with patch("tui_session.Path.read_text", return_value=str(1024**3)):
            driver = SessionDriver({"max_reservations": 2}, object())
        with closing(driver), ThreadPoolExecutor(max_workers=1) as pool:
            identity = self._identity("parent")
            self._offered(
                driver.prepare(identity, encode(parent)), self._agent("offer", "child")
            )
            cancelled = Event()
            waiting = pool.submit(
                driver.prepare,
                self._identity("ordinary"),
                encode(parent),
                cancel_event=cancelled,
            )
            try:
                end = time.monotonic() + 2
                while (
                    not driver.waiters and not waiting.done() and time.monotonic() < end
                ):
                    time.sleep(0.005)
                self.assertEqual(len(driver.waiters), 1)
                with closing(
                    driver.prepare({**identity, "agent_hint": "child"}, encode(child))
                ):
                    self.assertEqual(driver.capacity.snapshot().limit, 2)
                    self.assertEqual(driver.capacity.snapshot().in_use, 2)
                    self.assertFalse(waiting.done())
            finally:
                cancelled.set()
            with self.assertRaises(TimeoutError):
                waiting.result(2)
            self.assertFalse(driver.waiters)
            self.assertEqual(driver.capacity.snapshot().in_use, 1)

    def test_receipt_fork_borrows_only_the_waiting_parents_existing_spare(self):
        """分叉用既有物理余位，父回执可同时认领，另一个分叉仍须排队。@return 无。"""
        identity = {**self._identity("fork-while-waiting"), "native_cold_history": True,
                    "receipt_fork_session_protocol": True}
        tool = {"name": "LookupNote", "input_schema": {"type": "object"}}
        body = {**self._body(), "tools": [tool]}
        invocation = {"type": "tool_use", "id": "call", "name": tool["name"], "input": {}}
        raw = self._returning(body, [invocation], invocation["id"])

        def add_instruction(text):
            branch = json.loads(raw)
            branch["messages"][-1]["content"].append({"type": "text", "text": text})
            return encode(branch)

        launcher = SimpleNamespace(managed_oauth_enabled=lambda: True)
        for memory in ("max", str(1024**3)):
            with (
                self.subTest(memory=memory),
                patch("tui_session.Path.read_text", return_value=memory),
                closing(SessionDriver({"max_reservations": 2}, launcher)) as driver,
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                parent = self._offered(driver.prepare(identity, encode(body)), invocation)
                with closing(driver.prepare(identity, add_instruction("甲任务"))) as child:
                    self.assertIsNot(child.actor, parent)
                    self.assertTrue(child.actor.fork_borrowed_slot)
                    self.assertEqual(driver.capacity.snapshot().limit, 2)
                    self.assertEqual(driver.capacity.snapshot().in_use, 2)
                    cancelled = Event()
                    waiting = pool.submit(driver.prepare, identity, add_instruction("乙任务"), cancel_event=cancelled)
                    try:
                        deadline = time.monotonic() + 1
                        while not driver.waiters and not waiting.done() and time.monotonic() < deadline:
                            time.sleep(0.005)
                        self.assertEqual(len(driver.waiters), 1)
                        self.assertFalse(waiting.done())
                        with closing(driver.prepare({**identity, "continuation_only": True}, raw)) as original:
                            self.assertIs(original.actor, parent)
                            self.assertEqual(original.answers["call"]["content"], "合成回执")
                            self.assertEqual(driver.capacity.snapshot().in_use, 2)
                    finally:
                        cancelled.set()
                    with self.assertRaises(TimeoutError):
                        waiting.result(2)
                self.assertFalse(driver.waiters)
                self.assertEqual(driver.capacity.snapshot().in_use, 1)

    def test_agent_resident_budget_respects_cgroup_and_reports_disjoint_parent_chains(
        self,
    ):
        """单父和多棵依赖树占满真实 RAM 时，子请求可及时得到容量反馈。@return 无。"""
        for concurrency, memory, sessions in (
            (1, "max", ("a",)),
            (1, str(512 * 1024**2), ("a",)),
            (2, str(768 * 1024**2), ("a", "b")),
        ):
            with (
                self.subTest(memory=memory),
                patch("tui_session.Path.read_text", return_value=memory),
                closing(
                    SessionDriver({"max_reservations": 2 * concurrency}, object())
                ) as driver,
                ThreadPoolExecutor(max_workers=len(sessions)) as pool,
                patch("tui_session._AGENT_CAPACITY_WAIT_SECONDS", 0),
            ):
                for session in sessions:
                    self._offered(
                        driver.prepare(self._identity(session), encode(self._body())),
                        self._agent("tool-" + session, session),
                    )
                attempts = [
                    pool.submit(
                        driver.prepare,
                        {**self._identity(s), "agent_hint": s},
                        encode(
                            {
                                **self._body(),
                                "messages": [{"role": "user", "content": s}],
                            }
                        ),
                    )
                    for s in sessions
                ]
                done, _ = wait(attempts, timeout=2, return_when=FIRST_COMPLETED)
                self.assertTrue(done)
                self.assertTrue(
                    all(
                        isinstance(item.exception(), SubagentCapacityError)
                        for item in done
                    )
                )
                self.assertEqual(driver.capacity.snapshot().in_use, len(sessions))
                # 先收到容量失败的父轮退场，单独清理剩余的准备线程。
                driver.close()

    @staticmethod
    def _returning(body, group, *ids):
        return encode(
            {
                **body,
                "messages": [
                    *body["messages"],
                    {"role": "assistant", "content": group},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": item,
                                "content": "合成回执",
                            }
                            for item in ids
                        ],
                    },
                ],
            }
        )

    def _background_returning(self, body, group, **agents):
        returned = json.loads(self._returning(body, group, *agents))
        for receipt in returned["messages"][-1]["content"]:
            hint = agents[receipt["tool_use_id"]]
            receipt["content"] = [
                {
                    "type": "text",
                    "text": (
                        "Async agent launched successfully. (This tool result is internal metadata)\n"
                        f"agentId: {hint} (internal ID - do not mention to user.)\n"
                    ),
                }
            ]
            receipt["content"].append({"type": "text", "text": "原版 CLI 的额外上下文"})
        return encode(returned)

    @staticmethod
    def _finish_background(parent, reply):
        reply.send({})
        with parent.changed:
            parent.expected = None
            reply.completed = True
        reply.close()

    def test_agent_branch_keeps_parent_and_nested_tool_receipts_on_original_actors(
        self,
    ):
        """校验真实工具声明会产生独立子租约，子工具回执不会落到父或兄弟。@return 无。"""
        parent = self._body()
        child = {
            **parent,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "子一"}]}
            ],
        }
        sibling = {**parent, "messages": [{"role": "user", "content": "子二"}]}
        ident = self._identity("shared")
        group = [self._agent("offer-a", "子一"), self._agent("offer-b", "子二")]
        with closing(self._driver(3)) as driver:
            ancestor = self._offered(driver.prepare(ident, encode(parent)), *group)
            for bad in (
                {**ident, "agent_hint": "a", "principal_id": 10},
                {**ident, "agent_hint": "a", "session_id": "elsewhere"},
            ):
                with self.assertRaises(SubagentBindingError):
                    driver.prepare(bad, encode(child))
            with self.assertRaises(SubagentBindingError):
                driver.prepare({**ident, "agent_hint": "a"}, encode(parent))
            first = driver.prepare({**ident, "agent_hint": "a"}, encode(child))
            second = driver.prepare({**ident, "agent_hint": "b"}, encode(sibling))
            self.assertEqual(driver.capacity.snapshot().in_use, 3)
            self.assertEqual(
                len(
                    {
                        ancestor.reservation["session_id"],
                        first.actor.reservation["session_id"],
                        second.actor.reservation["session_id"],
                    }
                ),
                3,
            )
            with self.assertRaises(SubagentBindingError):
                driver.prepare({**ident, "agent_hint": "new-alias"}, encode(child))
            read = {"type": "tool_use", "name": "Read", "id": "child-read", "input": {}}
            child_actor = self._offered(first, read)
            # 此测试直接登记合成输出，显式标记子轮已越过一次提交边界。
            child_actor.agent_offer.submitted = True
            returned = self._returning(child, [read], "child-read")
            for hint in ({**ident, "agent_hint": "b"}, ident):
                with self.assertRaises(ValueError):
                    driver.prepare(hint, returned)
            with closing(
                driver.prepare({**ident, "agent_hint": "a"}, returned)
            ) as resume:
                self.assertIs(resume.actor, child_actor)
            with closing(
                driver.prepare(
                    ident, self._returning(parent, group, "offer-a", "offer-b")
                )
            ) as resume:
                self.assertIs(resume.actor, ancestor)
            second.close()
            driver._retire(child_actor)
            with self.assertRaises(SubagentBindingError):
                driver.prepare({**ident, "agent_hint": "replay"}, encode(child))

    def test_agent_dependency_limit_fails_before_model_and_releases_fifo(self):
        """C1 父轮以及 C2 的两级父链占满时拒绝同步子轮，保持原父等候。@return 无。"""
        parent = self._body()
        child = {**parent, "messages": [{"role": "user", "content": "子轮"}]}
        grandchild = {**parent, "messages": [{"role": "user", "content": "孙轮"}]}
        ident = self._identity("same")
        with patch("tui_session._AGENT_CAPACITY_WAIT_SECONDS", 0.0):
            for limit in (1, 2):
                with self.subTest(limit=limit), closing(self._driver(limit)) as driver:
                    parent_actor = self._offered(
                        driver.prepare(ident, encode(parent)),
                        self._agent("child", "子轮"),
                    )
                    leaf = child
                    if limit == 2:
                        handle = driver.prepare(
                            {**ident, "agent_hint": "a"}, encode(child)
                        )
                        self._offered(handle, self._agent("nested", "孙轮"))
                        leaf = grandchild
                    with self.assertRaises(SubagentCapacityError):
                        driver.prepare({**ident, "agent_hint": "next"}, encode(leaf))
                    self.assertEqual(driver.capacity.snapshot().in_use, limit)
                    self.assertEqual(len(driver.waiters), 0)
                    self.assertFalse(parent_actor.dead.is_set())

    def _native_agent_request(self):
        identity = {**self._identity("410ebf12-e3f7-4f2f-8641-6ecba5db26ee"),
                    "input_format": "claude_code", "receipt_fork_session_protocol": True}
        body = {**self._body(),
                "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                "metadata": {"user_id": json.dumps({"session_id": identity["session_id"],
                                                     "account_uuid": "", "device_id": "a" * 64})},
                "tools": [{"name": "Agent", "input_schema": {"type": "object"}}]}
        return identity, body

    def test_foreground_line_feed_uses_independent_history_and_own_tool_receipt(self):
        """四个前台首轮保留原文与系统消息，各自的回填只能提交一次。@return 无。"""
        identity, body = self._native_agent_request()
        group = [self._agent(f"task-{i}", f"合成任务 {i}") for i in range(4)]
        for tool in group:
            tool["input"]["run_in_background"] = False
        children = [{**identity, "agent_hint": f"a{i:016x}"} for i in range(4)]
        requests = [{**body, "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
                     "messages": [{"role": "user", "content": [{"type": "text", "text": f"合成任务 {i}\n"}]},
                                  {"role": "system", "content": "本轮规则"}]} for i in range(4)]
        with closing(self._driver(8, physical=9)) as driver, ThreadPoolExecutor(4) as pool, ExitStack() as stack:
            driver.direct_mode = driver.managed_oauth = True
            parent = self._offered(driver.prepare(identity, encode(body)), *group)
            cancelled = Event()
            stack.callback(cancelled.set)
            pending = [pool.submit(driver.prepare, child, encode(request), cancel_event=cancelled)
                       for child, request in zip(children, requests)]
            handles = [stack.enter_context(closing(item.result(1))) for item in pending]
            self.assertEqual(driver.capacity.snapshot().in_use, 5)
            self.assertEqual(len({handle.actor.fork_session for handle in handles}), 4)
            for handle, request in zip(handles, requests):
                self.assertIsNone(handle.actor.agent_offer)
                self.assertFalse(handle.actor.fork_borrowed_slot)
                self.assertEqual(handle.direct_options["messages"], request["messages"])
            self.assertTrue(all(offer.claimed is None and not offer.submitted for offer in parent.agent_offers.values()))
            read = {"type": "tool_use", "name": "Read", "id": "child-read", "input": {}}
            owner = self._offered(handles[0], read)
            result = self._returning(requests[0], [read], "child-read")
            with self.assertRaises(ValueError):
                driver.prepare({**children[1], "continuation_only": True}, result)
            with closing(driver.prepare({**children[0], "continuation_only": True}, result)) as receipt:
                self.assertIs(receipt.actor, owner)
                with closing(receipt.send({})), self.assertRaises(ValueError):
                    receipt.send({})
            follow = json.loads(result)
            follow["messages"].extend([{"role": "assistant", "content": "已读取"},
                                       {"role": "user", "content": "继续核对"}])
            with closing(driver.prepare(children[0], encode(follow))) as next_turn:
                self.assertIsNone(next_turn.actor.agent_offer)
                self.assertNotEqual(next_turn.actor.fork_session, owner.fork_session)
                self.assertEqual(next_turn.direct_options["messages"], follow["messages"])
            returned = self._returning(body, group, *(tool["id"] for tool in group))
            with closing(driver.prepare({**identity, "continuation_only": True}, returned)) as continuation:
                self.assertIs(continuation.actor, parent)
                self.assertEqual(set(continuation.answers), set(parent.agent_offers))

    def test_foreground_line_feed_waits_for_close_and_never_borrows_dependency_slot(self):
        """未封闭前保留派工等待，封闭后按普通位排队，可取消且保留精确提示资格。@return 无。"""
        identity, body = self._native_agent_request()
        tool = self._agent("task", "前台任务")
        tool["input"]["run_in_background"] = False
        candidate = {**identity, "agent_hint": "child"}
        def child(text):
            return encode({**body, "messages": [{"role": "user", "content": text}]})

        with closing(self._driver(1, physical=2)) as driver, ThreadPoolExecutor(1) as pool, ExitStack() as stack:
            driver.direct_mode = driver.managed_oauth = True
            handle = stack.enter_context(closing(driver.prepare(identity, encode(body))))
            parent = handle.actor
            parent.history = handle.history
            step = parent.step = WireStep(body["tools"])
            step.observe({"type": "message_start", "message": {}})
            step.observe({"type": "content_block_start", "index": 0, "content_block": tool})
            parent._observe(step, {"type": "content_block_stop", "index": 0})
            cancelled = Event()
            stack.callback(cancelled.set)
            pending = pool.submit(driver.prepare, candidate, child("前台任务\n"), cancel_event=cancelled)
            end = time.monotonic() + 1
            while not driver.waiters and time.monotonic() < end:
                time.sleep(.005)
            (ticket,) = driver.waiters
            self.assertFalse(ticket.fork)
            with self.assertRaises(SubagentAmbiguousError):
                driver.prepare({**candidate, "reservation_id": "during-stream"}, child("前台任务\n"))
            step.observe({"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
            parent._observe(step, {"type": "message_stop"})
            end = time.monotonic() + 1
            while not ticket.fork and time.monotonic() < end:
                time.sleep(.005)
            self.assertTrue(ticket.fork)
            self.assertFalse(driver._eligible(ticket, False))
            self.assertEqual(driver._waiter_dependency(ticket), 0)
            self.assertFalse(pending.done())
            with self.assertRaises(SubagentAmbiguousError):
                driver.prepare({**candidate, "reservation_id": "during-queue"}, child("前台任务\n"))
            cancelled.set()
            with self.assertRaises(TimeoutError):
                pending.result(1)
            self.assertFalse(driver.waiters)
            self.assertEqual(driver.capacity.snapshot().in_use, 1)
            self.assertIsNone(parent.agent_offers["task"].claimed)
            with closing(driver.prepare(candidate, child("前台任务"))) as exact:
                self.assertIs(exact.actor.agent_offer, parent.agent_offers["task"])

    def test_foreground_line_feed_reentry_ends_with_the_original_reservation(self):
        """同一子任务并发只准一次首轮，取消、换文、换 ID 与已收口的下一问各自继续。@return 无。"""
        identity, body = self._native_agent_request()
        tool = self._agent("task", "前台任务")
        tool["input"]["run_in_background"] = False
        child = {**identity, "agent_hint": "child"}
        request = {**body, "messages": [{"role": "user", "content": "前台任务\n"},
                                        {"role": "system", "content": "本轮规则"}]}
        raw = encode(request)
        with closing(self._driver(5)) as driver:
            driver.direct_mode = driver.managed_oauth = True
            parent = self._offered(driver.prepare(identity, encode(body)), tool)
            with closing(driver.prepare({**child, "reservation_id": "first"}, raw)):
                for duplicate in (raw, json.dumps(request, sort_keys=True).encode(), encode({**request, "stream": False})):
                    with self.assertRaises(SubagentAmbiguousError):
                        driver.prepare({**child, "reservation_id": "duplicate"}, duplicate)
                changed = encode({**request, "messages": [request["messages"][0], {"role": "system", "content": "新规则"}]})
                for candidate, payload in ((child, changed), (child, encode({**request, "tools": []})),
                                           (child, encode({**request, "model": "other"})),
                                           ({**child, "agent_hint": "another"}, raw)):
                    with closing(driver.prepare(candidate, payload)) as separate:
                        self.assertIsNone(separate.actor.agent_offer)
            with closing(driver.prepare({**child, "reservation_id": "retry"}, raw)) as retry:
                with closing(retry.send({})):
                    with self.assertRaises(SubagentAmbiguousError):
                        driver.prepare(child, raw)
                    # 后到的启动回执仍归原工具。同文在途期间不能从后台入口再领一次。
                    self._finish_background(parent, driver.prepare(
                        {**identity, "continuation_only": True}, self._background_returning(body, [tool], task="child")))
                    with self.assertRaises(SubagentAmbiguousError):
                        driver.prepare(child, raw)
                    self.assertIsNone(retry.actor.agent_offer)
            with closing(driver.prepare(child, raw)) as background:
                self.assertEqual(background.actor.agent_offer.background_id, "child")

    def test_native_line_feed_preserves_background_ids_and_ambiguous_dispatch(self):
        """后台、未指定、同提示、定向及旧宿主均等原回执，已到达的后台身份优先。@return 无。"""
        for case in ("background", "unspecified", "same_prompt", "directed", "legacy", "already_received"):
            with (self.subTest(case=case), closing(self._driver(4)) as driver,
                  ThreadPoolExecutor(2) as pool, ExitStack() as stack):
                driver.direct_mode = driver.managed_oauth = True
                identity, body = self._native_agent_request()
                agents = {"first": "agentA"}
                if case == "same_prompt":
                    agents["second"] = "agentB"
                group = [self._agent(key, "同一任务") for key in agents]
                if case != "unspecified":
                    for tool in group:
                        tool["input"]["run_in_background"] = case == "background"
                texts = [{"type": "text", "text": "同一任务\n"}]
                if case == "directed":
                    body["tools"].append({"name": "SendMessage", "input_schema": {"type": "object"}})
                    group.append({"type": "tool_use", "id": "note", "name": "SendMessage",
                                  "input": {"to": "agentA", "message": "追加"}})
                    texts.append({"type": "text", "text": "The coordinator sent a message while you were working:\n追加"
                                   "\n\nAddress this before completing your current task."})
                parent = self._offered(driver.prepare(identity, encode(body)), *group)
                receipt = self._background_returning(body, group, **agents)
                if case == "directed":
                    reply = json.loads(receipt)
                    reply["messages"][-1]["content"].append({"type": "tool_result", "tool_use_id": "note",
                                                            "content": "已送达"})
                    receipt = encode(reply)
                returned = {**identity, "continuation_only": True}
                if case == "already_received":
                    self._finish_background(parent, driver.prepare(returned, receipt))
                if case == "legacy":
                    identity.pop("receipt_fork_session_protocol")
                cancelled = Event()
                stack.callback(cancelled.set)
                raw = encode({**body, "messages": [{"role": "user", "content": texts}]})
                pending = {key: pool.submit(driver.prepare, {**identity, "agent_hint": hint}, raw,
                                            cancel_event=cancelled) for key, hint in reversed(agents.items())}
                if case != "already_received":
                    end = time.monotonic() + 1
                    while len(driver.waiters) < len(agents) and time.monotonic() < end:
                        time.sleep(.005)
                    self.assertEqual(len(driver.waiters), len(agents))
                    self.assertTrue(all(ticket.exact_receipt_only for ticket in driver.waiters))
                    self.assertEqual(driver.capacity.snapshot().in_use, 1)
                    self._finish_background(parent, driver.prepare(returned, receipt))
                for key, future in pending.items():
                    handle = stack.enter_context(closing(future.result(1)))
                    self.assertEqual(handle.actor.agent_offer.tool_digest, sha256(key.encode()).digest())
                    self.assertEqual(handle.actor.agent_offer.background_id, agents[key])
                    self.assertEqual(handle.direct_options["messages"][0]["content"], texts)

    def test_native_pressure_parks_parent_and_keeps_sync_siblings_bound(self):
        """单进程满载时，已交付的父工具停放后允许两个同步子代理依次进入。@return 无。"""
        identity, body = self._native_agent_request()
        group = [self._agent(name, f"任务 {name}") for name in ("first", "second")]

        def child_request(name):
            return encode({**body, "messages": [{"role": "user", "content": f"任务 {name}"}]})

        with closing(self._driver()) as driver, ThreadPoolExecutor(1) as pool:
            driver.direct_mode = driver.managed_oauth = True
            parent = self._offered(driver.prepare(identity, encode(body)), *group)
            revision = parent.receipt_revision
            cancelled = Event()
            with patch("tui_session._AGENT_CAPACITY_WAIT_SECONDS", 1):
                pending = pool.submit(driver.prepare, {**identity, "agent_hint": "cancel"}, child_request("first"),
                                      cancel_event=cancelled)
                end = time.monotonic() + 1
                while not driver.waiters and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertTrue(driver.waiters)
                self.assertFalse(parent.dead.is_set())
                cancelled.set()
                with self.assertRaises(TimeoutError):
                    pending.result(1)

                pending = pool.submit(driver.prepare, {**identity, "agent_hint": "a"}, child_request("first"))
                with parent.changed:
                    parent.parked_at -= 61
                self.assertTrue(parent.dead.wait(1))
                self.assertFalse(pending.done())
                self.assertEqual(driver.capacity.snapshot().in_use, 1)
                self.assertTrue(driver.checkpoints.parked(parent.identity, digest(["first", "second"])))
                driver._retire(parent)
                with closing(pending.result(1)) as first:
                    self.assertEqual(first.actor.agent_offer.parked_revision, revision)
                    with closing(first.send({})):
                        pass

            with closing(driver.prepare({**identity, "agent_hint": "b"}, child_request("second"))) as second:
                self.assertEqual(second.actor.agent_offer.tool_digest, sha256(b"second").digest())
                with closing(second.send({})):
                    pass
            returned = {**identity, "continuation_only": True}
            with closing(driver.prepare(returned, self._returning(body, group, "first", "second"))) as receipt:
                self.assertEqual(receipt.kind, "recovered")
                self.assertEqual(receipt.actor.receipt_revision, revision)
                self.assertEqual(set(receipt.answers), {"first", "second"})
                with closing(receipt.send({})):
                    self.assertFalse(driver.parked_agents)

    def test_single_ordinary_slot_can_lend_only_to_a_verified_waiting_child(self):
        """并发一时保留普通槽限制，父轮待回执期间仅已登记子轮可借物理余量。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "子轮"}]}
        identity = self._identity("parent")
        group = [self._agent("offer", "子轮")]
        with (
            closing(self._driver(1, physical=2)) as driver,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            parent = self._offered(driver.prepare(identity, encode(body)), *group)
            ordinary = pool.submit(
                driver.prepare, self._identity("ordinary"), encode(body)
            )
            end = time.monotonic() + 2
            while not driver.waiters and not ordinary.done() and time.monotonic() < end:
                time.sleep(0.005)
            self.assertEqual(len(driver.waiters), 1)
            self.assertEqual(driver.capacity.snapshot().in_use, 1)
            with self.assertRaises(SubagentBindingError):
                driver.prepare({**identity, "agent_hint": "unrelated"}, encode(body))
            with closing(
                driver.prepare({**identity, "agent_hint": "child"}, encode(child))
            ) as admitted:
                self.assertIs(admitted.actor.agent_offer.parent, parent)
                self.assertEqual(driver.capacity.snapshot().in_use, 2)
                self.assertFalse(ordinary.done())
            with closing(
                driver.prepare(identity, self._returning(body, group, "offer"))
            ) as resume:
                self.assertIs(resume.actor, parent)
            self.assertFalse(ordinary.done())
            driver._retire(parent)
            with closing(ordinary.result(2)):
                self.assertEqual(driver.capacity.snapshot().in_use, 1)
            self.assertTrue(driver.idle())

    def test_agent_cancelled_in_queue_returns_its_offer_and_keeps_fifo(self):
        """取消等待不消耗已登记工具，排队的新轮依原到达顺序获得同一硬槽。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "子轮"}]}
        ident = self._identity("same")
        with (
            closing(self._driver(2)) as driver,
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            actor = self._offered(
                driver.prepare(ident, encode(body)), self._agent("offer", "子轮")
            )
            busy = driver.prepare(self._identity("busy"), encode(body))
            cancel = Event()
            cancelled = pool.submit(
                driver.prepare,
                {**ident, "agent_hint": "a"},
                encode(child),
                cancel_event=cancel,
            )
            while not driver.waiters and not cancelled.done():
                time.sleep(0.005)
            plain = pool.submit(driver.prepare, self._identity("ahead"), encode(body))
            while len(driver.waiters) < 2 and not plain.done():
                time.sleep(0.005)
            cancel.set()
            with self.assertRaises(TimeoutError):
                cancelled.result(2)
            again = pool.submit(
                driver.prepare, {**ident, "agent_hint": "a"}, encode(child)
            )
            busy.close()
            with closing(plain.result(2)):
                self.assertFalse(again.done())
            with closing(again.result(2)) as child_handle:
                self.assertIs(child_handle.actor.agent_offer.parent, actor)

    def test_verified_background_receipt_allows_child_after_single_slot_parent(self):
        """后台原工具回执能在短窗口内自然释放 C1 的父租约。@return 无。"""
        parent = self._body()
        child = {**parent, "messages": [{"role": "user", "content": "子轮"}]}
        identity = self._identity("shared")
        offer = self._agent("offer", "子轮")
        with (
            closing(self._driver(1)) as driver,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            actor = self._offered(driver.prepare(identity, encode(parent)), offer)
            queued = pool.submit(
                driver.prepare, {**identity, "agent_hint": "agent"}, encode(child)
            )
            while not driver.waiters and not queued.done():
                time.sleep(0.005)
            self.assertFalse(queued.done())
            self._finish_background(
                actor,
                driver.prepare(
                    identity, self._background_returning(parent, [offer], offer="agent")
                ),
            )
            with closing(queued.result(2)) as next_turn:
                self.assertIsNot(next_turn.actor, actor)
                self.assertEqual(driver.capacity.snapshot().in_use, 1)

    def test_denied_parent_receipt_wakes_and_rejects_queued_child_before_retirement(
        self,
    ):
        """失败回执结束父等待，排队子轮在父进程仍驻留时即拒绝。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "子轮"}]}
        identity = self._identity("shared")
        candidate = {**identity, "agent_hint": "agent"}
        offer = self._agent("offer", "子轮")
        with (
            closing(self._driver(1)) as driver,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            parent = self._offered(driver.prepare(identity, encode(body)), offer)
            queued = pool.submit(driver.prepare, candidate, encode(child))
            end = time.monotonic() + 1
            while not driver.waiters and time.monotonic() < end:
                time.sleep(0.005)
            self.assertEqual(len(driver.waiters), 1)
            raw = json.loads(self._background_returning(body, [offer], offer="agent"))
            raw["messages"][-1]["content"][0]["is_error"] = True
            with closing(driver.prepare(identity, encode(raw))) as denied:
                denied.send({})
                with self.assertRaises(SubagentBindingError):
                    queued.result(1)
                self.assertFalse(parent.retired.is_set())
                self.assertEqual(driver.capacity.snapshot().in_use, 1)
                self.assertFalse(driver.waiters)
                self.assertFalse(driver.background_agents)
                with parent.changed:
                    parent.expected = None
                    denied.completed = True
            self.assertTrue(parent.retired.is_set())
            with self.assertRaises(SubagentBindingError):
                driver.prepare(candidate, encode(child))

    def test_denied_parent_receipt_blocks_model_after_child_send(self):
        """前台子终端已获准启动时，后到失败回执仍阻止尚未认领的模型请求。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "子轮"}]}
        identity = self._identity("shared")
        offer = self._agent("offer", "子轮")
        with closing(self._driver(1, physical=2)) as driver:
            driver.launcher = SimpleNamespace(local_model_response=Mock())
            parent = self._offered(driver.prepare(identity, encode(body)), offer)
            with closing(
                driver.prepare({**identity, "agent_hint": "agent"}, encode(child))
            ) as prepared:
                prepared.send({})
                actor = prepared.actor
                actor.step = SimpleNamespace(native=("turn", 1), claimed=False)
                raw = json.loads(
                    self._background_returning(body, [offer], offer="agent")
                )
                raw["messages"][-1]["content"][0]["is_error"] = True
                with (
                    closing(driver.prepare(identity, encode(raw))) as denied,
                    patch.object(actor, "_main_request", return_value=True),
                ):
                    denied.send({})
                    with self.assertRaises(SubagentBindingError):
                        actor.serve_model(Mock(), {})
                    self.assertFalse(actor.step.claimed)
                    driver.launcher.local_model_response.assert_not_called()
                    self.assertFalse(driver.background_agents)
                    self.assertFalse(parent.dead.is_set())

    def test_background_child_first_arrives_after_normal_parent_exit(self):
        """正常退出只保留本代的启动配对，迟到子轮用空闲普通名额。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "后台子轮"}]}
        identity = self._identity("shared")
        offer = self._agent("offer", "后台子轮")
        with closing(self._driver(1)) as driver:
            parent = self._offered(driver.prepare(identity, encode(body)), offer)
            self._finish_background(
                parent,
                driver.prepare(
                    identity, self._background_returning(body, [offer], offer="agent")
                ),
            )
            self.assertTrue(parent.retired.is_set())
            self.assertEqual(driver.capacity.snapshot().in_use, 0)
            candidate = {**identity, "agent_hint": "agent"}
            for override in (
                {"agent_hint": "unknown"},
                {"principal_id": 10},
                {"account_id": 2},
                {"generation": 2},
                {"session_id": "other"},
            ):
                with self.assertRaises(SubagentBindingError):
                    driver.prepare({**candidate, **override}, encode(child))
            with self.assertRaises(SubagentBindingError):
                driver.prepare(candidate, encode(body))
            with closing(driver.prepare(candidate, encode(child))) as reserved:
                proof = reserved.actor.agent_offer
                self.assertIsNone(proof.parent)
                self.assertEqual(proof.tool_digest, sha256(b"offer").digest())
                reserved.send({})
            with self.assertRaises(SubagentBindingError):
                driver.prepare(candidate, encode(child))

    def test_background_provider_rejection_returns_only_the_original_child_claim(self):
        """已知上游拒绝允许外层重新发问；传输结果未知或子 ID 不同仍由原归属处理。@return 无。"""
        body = self._body()
        parent_id = self._identity("retry-child")
        child_id = {**parent_id, "agent_hint": "child"}
        raw = encode({**body, "messages": [{"role": "user", "content": "统计行数\n"}]})
        for source, retry in (("managed_oauth_http", True), ("local_provider_event", False)):
            with self.subTest(source=source), closing(self._driver(2)) as driver:
                dispatch = self._agent("launch", "统计行数")
                parent = self._offered(driver.prepare(parent_id, encode(body)), dispatch)
                self._finish_background(parent, driver.prepare(parent_id,
                    self._background_returning(body, [dispatch], launch="child")))
                with closing(driver.prepare(child_id, raw)) as child:
                    child.send({})
                    child.actor.step = WireStep([])
                    child.actor.abort(ModelResponseError(400, b"", source=source))
                with self.assertRaises(SubagentBindingError):
                    driver.prepare({**child_id, "agent_hint": "other"}, raw)
                if retry:
                    with closing(driver.prepare(child_id, raw)) as again:
                        self.assertIs(again.actor.agent_offer, driver.background_agents[(*parent.identity, "child")])
                else:
                    with self.assertRaises(SubagentBindingError):
                        driver.prepare(child_id, raw)

    def test_background_child_receipt_accepts_one_cli_line_feed(self):
        """启动回执与子 ID 配对后，仅兼容首轮业务文本多一个换行。@return 无。"""
        body = self._body()
        identity = self._identity("shared")
        candidate = {**identity, "agent_hint": "child"}
        offer = self._agent("offer", "原提示")

        def request(text):
            return encode({**body, "messages": [{"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>\n上下文\n</system-reminder>"},
                {"type": "text", "text": text},
            ]}]})

        with closing(self._driver(1)) as driver, ThreadPoolExecutor(max_workers=1) as pool:
            parent = self._offered(driver.prepare(identity, encode(body)), offer)
            for text in ("原提示 ", "原提示\n\n", "原提示\r\n"):
                with self.assertRaises(SubagentBindingError):
                    driver.prepare(candidate, request(text))
            pending = pool.submit(driver.prepare, candidate, request("原提示\n"))
            end = time.monotonic() + 2
            while not driver.waiters and not pending.done() and time.monotonic() < end:
                time.sleep(0.01)
            self.assertTrue(driver.waiters)
            self._finish_background(parent, driver.prepare(
                identity, self._background_returning(body, [offer], offer="child")))
            with closing(pending.result(3)) as reserved:
                self.assertEqual(reserved.actor.agent_offer.tool_digest, sha256(b"offer").digest())
                reserved.send({})
            with self.assertRaises(SubagentBindingError):
                driver.prepare(candidate, request("原提示\n"))

    def test_cli_groups_agent_text_without_changing_tools_or_signatures(self):
        """原版 CC 按同类原序交还文本及工具，比较后仍保留客户端原文。@return 无。"""
        body = self._body()
        first, second = self._agent("a", "一"), self._agent("b", "二")
        text = {"type": "text", "text": "进度"}
        expected = [first, {"type": "text", "text": sha256("进度".encode()).hexdigest()}, second]
        messages = json.loads(self._returning(body, [text, first, second], "a", "b"))["messages"]
        history = history_digest(body["messages"])
        self.assertEqual(set(tool_receipts(messages, history, expected, input_format="claude_code")), {"a", "b"})
        with self.assertRaises(ValueError):
            tool_receipts(messages, history, expected)
        for blocks in ([text, second, first], [{**text, "text": "变化"}, first, second],
                       [text, first, {**second, "input": first["input"]}]):
            messages[-2]["content"] = blocks
            with self.assertRaises(ValueError):
                tool_receipts(messages, history, expected, input_format="claude_code")
        signed = {"type": "thinking", "thinking": "推理", "signature": "签名"}
        messages[-2]["content"] = [text, signed, first, second]
        with self.assertRaises(ValueError):
            tool_receipts(messages, history, [signed, *expected], input_format="claude_code")

    def test_cli_groups_interleaved_read_and_glob_text_before_its_receipts(self):
        """原版客户端可按同类原序归并文本与工具，活跃和磁盘比较均保留字段校验。@return 无。"""
        first_text = {"type": "text", "text": "第一段"}
        second_text = {"type": "text", "text": "工具之间的第二段"}
        read = {"type": "tool_use", "id": "read", "name": "Read", "input": {"file_path": "fixture.txt"}}
        glob = {"type": "tool_use", "id": "glob", "name": "Glob", "input": {"pattern": "fixture-*.txt"}}
        expected = [first_text, read, second_text, glob]
        history = self._body()["messages"]
        results = [{"type": "tool_result", "tool_use_id": identifier, "content": "合成结果"}
                   for identifier in ("glob", "read")]

        def messages(content):
            return [*history, {"role": "assistant", "content": content}, {"role": "user", "content": results}]

        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                frozen = [{**block, "text": sha256(block["text"].encode()).hexdigest()}
                          if block["type"] == "text" else block for block in expected]
                if checkpoint:
                    frozen = [receipt_snapshot(block) for block in frozen]
                previous = history_digest(history)
                grouped = [first_text, second_text, read, glob]
                self.assertEqual(set(tool_receipts(messages(grouped), previous, frozen,
                                                  input_format="claude_code", checkpoint=checkpoint)), {"read", "glob"})
                for changed in ([second_text, first_text, read, glob], [first_text, second_text, glob, read],
                                [first_text, second_text, read, {**glob, "input": {"pattern": "other.txt"}}]):
                    with self.assertRaises(ValueError):
                        tool_receipts(messages(changed), previous, frozen, input_format="claude_code", checkpoint=checkpoint)
                with self.assertRaises(ValueError):
                    tool_receipts(messages(grouped), previous, frozen, checkpoint=checkpoint)

    def test_open_group_waits_until_tool_order_is_known(self):
        """同提示兄弟仍可能到达；组封闭且唯一时早于父终态认领。@return 无。"""
        identity, body = self._identity("streaming"), self._body()
        child = encode({**body, "messages": [{"role": "user", "content": "相同提示"}]})
        for sibling in (False, True):
            with self.subTest(sibling=sibling), closing(self._driver(3)) as driver, ThreadPoolExecutor(1) as pool:
                parent = driver.prepare(identity, encode(body))
                actor = parent.actor
                step = actor.step = WireStep([{"name": "Agent"}])
                step.observe({"type": "message_start", "message": {}})
                def dispatch(index):
                    block = self._agent(str(index), "相同提示")
                    actor._observe(step, {"type": "content_block_start", "index": index, "content_block": block})
                    actor._observe(step, {"type": "content_block_stop", "index": index})
                dispatch(0)
                pending = pool.submit(driver.prepare, {**identity, "agent_hint": "child"}, child)
                limit = time.monotonic() + 1
                while not driver.waiters and not pending.done() and time.monotonic() < limit:
                    time.sleep(.005)
                self.assertTrue(driver.waiters)
                if sibling:
                    dispatch(1)
                step.observe({"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
                actor._observe(step, {"type": "message_stop"})
                self.assertFalse(actor.finished)
                if sibling:
                    parent.close()
                    with self.assertRaises(SubagentBindingError):
                        pending.result(1)
                else:
                    with closing(pending.result(1)) as early:
                        self.assertIs(early.actor.agent_offer, actor.agent_offers["0"])

    def test_cancelled_parent_waiter_cannot_move_to_replacement_step(self):
        """取消父轮后，迟到的唤醒和同文新回执都不能将旧等待转入新派工。@return 无。"""
        body = self._body()
        identity = self._identity("same-session")
        candidate = {**identity, "agent_hint": "child"}
        child = encode({**body, "messages": [{"role": "user", "content": "相同任务"}]})
        for with_receipt in (False, True):
            with self.subTest(receipt=with_receipt), closing(self._driver(3)) as driver, ThreadPoolExecutor(1) as pool:
                original = driver.prepare(identity, encode(body))
                actor = original.actor
                step = actor.step = WireStep([{"name": "Agent"}])
                step.observe({"type": "message_start", "message": {}})
                step.observe({"type": "content_block_start", "index": 0,
                              "content_block": self._agent("old", "相同任务")})
                actor._observe(step, {"type": "content_block_stop", "index": 0})
                waiting = Event()
                claim = driver._claim_agent

                def observe_claim(*args):
                    result = claim(*args)
                    if result is None:
                        waiting.set()
                    return result

                with patch.object(driver, "_claim_agent", side_effect=observe_claim):
                    pending = pool.submit(driver.prepare, candidate, child)
                    self.assertTrue(waiting.wait(1))
                    # 控制原等待再次获取锁的顺序，覆盖替代派工比唤醒先就绪的情况。
                    with driver.lock:
                        original.close()
                        block = self._agent("replacement", "相同任务")
                        parent = self._offered(driver.prepare(identity, encode(body)), block)
                        if with_receipt:
                            self._finish_background(parent, driver.prepare(identity,
                                self._background_returning(body, [block], replacement="child")))
                    with self.assertRaises(SubagentBindingError):
                        pending.result(1)
                with closing(driver.prepare(candidate, child)) as fresh:
                    self.assertEqual(fresh.actor.agent_offer.tool_digest, sha256(b"replacement").digest())

    def test_closed_agent_block_and_late_directed_message(self):
        """父轮仍在输出时接纳等待者，随后用回执确认换行和定向消息。@return 无。"""
        body = self._body()
        identity = self._identity("streaming")
        hint = "child01"
        offer = self._agent("first", "合成任务")
        message = {"type": "tool_use", "name": "SendMessage", "id": "follow",
                   "input": {"to": hint, "message": "追加要求"}}
        text = "The coordinator sent a message while you were working:\n追加要求\n\nAddress this before completing your current task."
        def child(extra):
            return encode({**body, "messages": [{"role": "user", "content": [
                {"type": "text", "text": "合成任务\n"}, {"type": "text", "text": extra}]}]})
        with closing(self._driver(3)) as driver, ThreadPoolExecutor(1) as pool:
            handle = driver.prepare(identity, encode(body))
            actor = handle.actor
            actor.history = handle.history
            step = actor.step = WireStep([{"name": "Agent"}, {"name": "SendMessage"}])
            step.observe({"type": "message_start", "message": {}})
            for index, block in enumerate((offer, message)):
                step.observe({"type": "content_block_start", "index": index, "content_block": block})
                actor._observe(step, {"type": "content_block_stop", "index": index})
            candidate = {**identity, "agent_hint": hint}
            with patch("tui_session._AGENT_CAPACITY_WAIT_SECONDS", 0.01):
                pending = pool.submit(driver.prepare, candidate, child(text))
                end = time.monotonic() + 1
                while not driver.waiters and not pending.done() and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertTrue(driver.waiters)
                time.sleep(0.04)
                self.assertFalse(pending.done())
                step.observe({"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
                actor._observe(step, {"type": "message_stop"})
                step.final = [b"finished"]
                with actor.changed:
                    actor._finish_step()
                    actor.frame_batch = []
                    handle.sent = handle.completed = True
                handle.close()
                receipt = json.loads(self._background_returning(body, [offer, message], first=hint, follow="unused"))
                receipt["messages"][-1]["content"][1]["content"] = "delivered"
                self._finish_background(actor, driver.prepare(identity, encode(receipt)))
                with closing(pending.result(1)) as reserved:
                    self.assertEqual(reserved.raw, child(text))
                with self.assertRaises(SubagentBindingError):
                    driver.prepare(candidate, child(text.replace("追加要求", "其他要求")))
                with closing(driver.prepare(candidate, child(text))) as retry:
                    retry.send({})
                with self.assertRaises(SubagentBindingError):
                    driver.prepare(candidate, child(text))

    def test_same_prompt_siblings_wait_for_exact_background_ids(self):
        """相同提示不分配原工具，后到的回执精确拨给各 ID 所属分支。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "同一提示"}]}
        identity = self._identity("shared")
        group = [self._agent(name, "同一提示") for name in ("first", "second")]
        with (
            closing(self._driver(3)) as driver,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            parent = self._offered(driver.prepare(identity, encode(body)), *group)
            pending = {}
            for agent_id in ("agentB", "agentA"):
                pending[agent_id] = pool.submit(
                    driver.prepare, {**identity, "agent_hint": agent_id}, encode(child)
                )
                end = time.monotonic() + 1
                while len(driver.waiters) < len(pending) and time.monotonic() < end:
                    time.sleep(0.005)
            self.assertEqual(len(driver.waiters), 2)
            self.assertEqual(driver.capacity.snapshot().in_use, 1)
            self._finish_background(
                parent,
                driver.prepare(
                    identity,
                    self._background_returning(
                        body, group, first="agentA", second="agentB"
                    ),
                ),
            )
            first, second = [pending[hint].result(2) for hint in ("agentA", "agentB")]
            with closing(first), closing(second):
                self.assertNotEqual(
                    first.actor.reservation["session_id"],
                    second.actor.reservation["session_id"],
                )
                self.assertEqual(
                    first.actor.agent_offer.tool_digest, sha256(b"first").digest()
                )
                self.assertEqual(
                    second.actor.agent_offer.tool_digest, sha256(b"second").digest()
                )

    def test_unresolved_siblings_release_waiter_and_allow_later_exact_retry(self):
        """同提示兄弟在交接窗内无法区分时释放等待位置，迟到的原回执仍可认领。@return 无。"""
        body = self._body()
        child = encode(
            {**body, "messages": [{"role": "user", "content": "相同子任务"}]}
        )
        identity = self._identity("shared")
        group = [self._agent(name, "相同子任务") for name in ("first", "second")]
        with closing(self._driver(3)) as driver:
            parent = self._offered(driver.prepare(identity, encode(body)), *group)
            candidate = {**identity, "agent_hint": "agentB"}
            with patch("tui_session._AGENT_CAPACITY_WAIT_SECONDS", 0.02):
                with self.assertRaises(SubagentAmbiguousError):
                    driver.prepare(
                        {
                            **candidate,
                            "deadline_unix_ms": int(time.time() * 1000) + 500,
                        },
                        child,
                    )
            self.assertFalse(driver.waiters)
            self.assertEqual(driver.capacity.snapshot().in_use, 1)
            self.assertTrue(
                all(offer.claimed is None for offer in parent.agent_offers.values())
            )
            self._finish_background(
                parent,
                driver.prepare(
                    identity,
                    self._background_returning(
                        body, group, first="agentA", second="agentB"
                    ),
                ),
            )
            with closing(driver.prepare(candidate, child)) as retry:
                self.assertEqual(
                    retry.actor.agent_offer.tool_digest, sha256(b"second").digest()
                )

    def test_background_proofs_reject_cancelled_expired_or_ambiguous_receipts(self):
        """取消、重复后台 ID、失败和超期回执全部拒绝。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "后台"}]}
        identity = self._identity("shared")
        candidate = {**identity, "agent_hint": "agent"}
        for scenario in (
            "cancelled",
            "expired",
            "collision",
            "failed",
            "duplicate_reply",
        ):
            with self.subTest(scenario=scenario), closing(self._driver(1)) as driver:
                agents = {"first": "agent"}
                if scenario == "collision":
                    agents["second"] = "agent"
                group = [self._agent(name, "后台") for name in agents]
                parent = self._offered(driver.prepare(identity, encode(body)), *group)
                raw = self._background_returning(body, group, **agents)
                if scenario in ("failed", "duplicate_reply"):
                    error = json.loads(raw)
                    receipt = error["messages"][-1]["content"][0]
                    if scenario == "failed":
                        receipt["is_error"] = True
                    else:
                        receipt["content"].append(receipt["content"][0])
                    raw = encode(error)
                returned = driver.prepare(identity, raw)
                if scenario == "cancelled":
                    returned.send({})
                    returned.close()
                else:
                    self._finish_background(parent, returned)
                if scenario == "expired":
                    driver.background_agents[(*parent.identity, "agent")].until = 0
                with self.assertRaises(SubagentBindingError):
                    driver.prepare(candidate, encode(child))

    def test_nested_agent_requires_its_own_active_offer_and_can_use_capacity_three(
        self,
    ):
        """有第三个硬槽时通过真实依赖链准入孙轮，取消祖先后子分支不能提交。@return 无。"""
        body = self._body()
        child = {**body, "messages": [{"role": "user", "content": "子轮"}]}
        nested = {**body, "messages": [{"role": "user", "content": "孙轮"}]}
        identity = self._identity("same")
        with closing(self._driver(3)) as driver:
            original = self._offered(
                driver.prepare(identity, encode(body)), self._agent("first", "子轮")
            )
            second = self._offered(
                driver.prepare({**identity, "agent_hint": "child"}, encode(child)),
                self._agent("second", "孙轮"),
            )
            with closing(
                driver.prepare({**identity, "agent_hint": "nested"}, encode(nested))
            ) as third:
                self.assertIs(third.actor.agent_offer.parent, second)
                self.assertIs(second.agent_offer.parent, original)
                driver._retire(original)
                self.assertTrue(second.dead.is_set())
                driver._retire(second)
                self.assertTrue(third.actor.dead.is_set())
                with self.assertRaises(ValueError):
                    third.send({})

    def test_thread_start_failure_releases_pending_process_slot(self):
        """系统线程不足使监护线程启动失败时，原进程名额仍可收回。@return 无。"""
        with closing(self._driver()) as driver:
            handle = driver.prepare(self._identity("s"), json.dumps(self._body()))
            with (
                closing(handle),
                patch(
                    "tui_session.Thread.start",
                    side_effect=RuntimeError("thread unavailable"),
                ),
            ):
                with self.assertRaises(RuntimeError):
                    next(handle.send({}))
            self.assertTrue(driver.idle())
            self.assertEqual(driver.capacity.snapshot().in_use, 0)

    def test_cancellation_while_waiting_does_not_reserve_or_launch(self):
        """占用状态下的第二主体可在实际提交前取消。@return 无。"""
        data = json.dumps(self._body())
        with closing(self._driver()) as d, ThreadPoolExecutor(max_workers=1) as pool:
            with closing(d.prepare(self._identity("first"), data)):
                cancel = Event()
                fut = pool.submit(
                    d.prepare, self._identity("second"), data, cancel_event=cancel
                )
                end = time.monotonic() + 2
                while len(d.waiters) == 0 and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertEqual(len(d.waiters), 1)
                cancel.set()
                with self.assertRaises(TimeoutError):
                    fut.result(2)
                self.assertEqual(d.capacity.snapshot().in_use, 1)
            self.assertTrue(d.idle())
            self.assertEqual(d.capacity.snapshot().in_use, 0)

    def test_full_fifo_keeps_transport_slot_for_existing_tools(self):
        """等待新进程的队列满时拒绝额外请求，原工具仍能立即续轮。@return 无。"""
        request = self._body()
        with closing(self._driver()) as d, ThreadPoolExecutor(max_workers=1) as pool:
            first = d.prepare(self._identity("running"), json.dumps(request))
            actor = first.actor
            group = [
                {
                    "type": "tool_use",
                    "id": "read1",
                    "name": "Read",
                    "input": {"file_path": "a"},
                }
            ]
            with actor.changed:
                actor.history = first.history
                actor.expected = group
                first.sent = first.completed = True
            first.close()
            cancel = Event()
            queued = pool.submit(
                d.prepare,
                self._identity("waiting"),
                json.dumps(request),
                cancel_event=cancel,
            )
            try:
                end = time.monotonic() + 2
                while not len(d.waiters) and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertEqual(len(d.waiters), 1)
                with self.assertRaises(TimeoutError):
                    d.prepare(self._identity("overflow"), json.dumps(request))
                returned = {
                    "type": "tool_result",
                    "tool_use_id": "read1",
                    "content": "x",
                }
                request["messages"] += [
                    {"role": "assistant", "content": group},
                    {"role": "user", "content": [returned]},
                ]
                with closing(
                    d.prepare(self._identity("running"), json.dumps(request))
                ) as receipt:
                    self.assertEqual(receipt.kind, "continuation")
                    self.assertIs(receipt.actor, actor)
            finally:
                cancel.set()
                with self.assertRaises(TimeoutError):
                    queued.result(2)

    def test_same_session_new_request_waits_while_the_original_tool_can_continue(self):
        """主轮和标题共用全部归属时，标题只占一个等待位置，工具结果仍接回同一实例。@return 无。"""
        request = self._body()
        ident = self._identity("same")
        with closing(self._driver()) as d, ThreadPoolExecutor(max_workers=1) as pool:
            first = d.prepare(ident, encode(request))
            actor = first.actor
            title = pool.submit(
                d.prepare,
                dict(ident),
                encode(
                    {
                        **request,
                        "output_config": {
                            "format": {"type": "json_schema", "schema": {}}
                        },
                    }
                ),
            )
            try:
                end = time.monotonic() + 2
                while not d.waiters and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertEqual(len(d.waiters), 1)
                self.assertFalse(title.done())
                group = [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"file_path": "x"},
                        "id": "t",
                    }
                ]
                with actor.changed:
                    actor.expected, actor.history, actor.finished = (
                        group,
                        first.history,
                        True,
                    )
                    first.sent = first.completed = True
                first.close()
                returned = {
                    "type": "tool_result",
                    "tool_use_id": "t",
                    "content": "正确",
                }
                receipt_body = {
                    **request,
                    "messages": [
                        *request["messages"],
                        {"role": "assistant", "content": group},
                        {"role": "user", "content": [returned]},
                    ],
                }
                wait = ModelResponseError(429, b"", source="local_provider_backoff", retry_after=25)
                with patch.object(d, "launcher", SimpleNamespace(check_provider_backoff=Mock(side_effect=wait))):
                    with self.assertRaises(ModelResponseError) as error:
                        d.prepare(ident, encode(receipt_body))
                    self.assertEqual(error.exception.retry_after, 25)
                    self.assertIsNone(actor.claim)
                    self.assertEqual(actor.expected, group)
                with closing(d.prepare(ident, encode(receipt_body))) as receipt:
                    self.assertIs(receipt.actor, actor)
                    self.assertFalse(title.done())
                actor.abort()
                d._retire(actor)
                with closing(title.result(2)) as second:
                    self.assertEqual(second.kind, "new")
                    self.assertIsNot(second.actor, actor)
            finally:
                first.close()
                if not title.done():
                    actor.abort()
                    d._retire(actor)

    def test_accepts_multiple_tools_and_recovers_each_original_block(self):
        """仅已登记完整工具组可续接，保留每项的原 ID、文本和错误状态。@return 无。"""
        history = self._body()["messages"]
        registered = [
            {"type": "tool_use", "id": i, "name": "Read", "input": {"file_path": i}}
            for i in ("a", "b")
        ]
        results = [
            {
                "type": "tool_result",
                "tool_use_id": "b",
                "content": [{"type": "text", "text": "é"}],
            },
            {
                "type": "tool_result",
                "tool_use_id": "a",
                "is_error": True,
                "content": "拒绝",
            },
        ]

        def received(blocks):
            return [
                *history,
                {"role": "assistant", "content": registered},
                {"role": "user", "content": blocks},
            ]

        self.assertEqual(
            tool_receipts(received(results), history_digest(history), registered),
            {"b": results[0], "a": results[1]},
        )
        for wrong in (
            [results[0]],
            [results[0], results[0]],
            [dict(results[0], tool_use_id="c"), results[1]],
        ):
            with self.assertRaises(ValueError):
                tool_receipts(received(wrong), history_digest(history), registered)

    def test_live_receipt_preserves_original_tool_argument_types(self):
        """工具参数内的布尔值与数字不能替换，键序与同值数字表示可沿用。@return 无。"""
        history = self._body()["messages"]
        original = {"type": "tool_use", "id": "tool_typed", "name": "LookupNote",
                    "input": {"options": {"include_archived": False, "count": 1}}}
        result = {"type": "tool_result", "tool_use_id": original["id"], "content": "合成回执"}

        def receive(options):
            return [*history, {"role": "assistant", "content": [{**original, "input": {"options": options}}]},
                    {"role": "user", "content": [result]}]

        previous = history_digest(history)
        matching = {"count": 1.0, "include_archived": False}
        self.assertEqual(tool_receipts(receive(matching), previous, [original]), {original["id"]: result})
        with self.assertRaisesRegex(ValueError, "原轮助手内容或工具声明发生变化"):
            tool_receipts(receive({**matching, "include_archived": 0}), previous, [original])

    def test_consecutive_tool_turns_deliver_only_the_current_receipts(self):
        """连续两轮工具结果均能开启原进程的下一步，同轮重复回调仍被拒绝。@return 无。"""
        request = {
            **self._body(),
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        }
        identity = self._identity("multi-turn")
        group = [{"type": "tool_use", "name": "Read", "id": "first", "input": {}}]
        with (
            closing(self._driver()) as driver,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            driver.launcher = Mock()
            with closing(driver.prepare(identity, encode(request))) as first:
                actor = first.actor
                actor.expected, actor.history = group, first.history
                first.sent = first.completed = True
            for index, next_id in enumerate(("second", "third"), 1):
                tool_id = group[0]["id"]
                result = {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": tool_id,
                }
                request["messages"].extend(
                    [
                        {"role": "assistant", "content": group},
                        {"role": "user", "content": [result]},
                    ]
                )
                identity["body_policy"] = {"sub2api": True, "ttl": "5m" if index == 1 else "1h", "adaptive": False}
                if index == 1:
                    bad = {**request, "thinking": {"type": "disabled"},
                           "context_management": {"edits": [{"type": "clear_thinking_20251015"}]}}
                    with self.assertRaisesRegex(ValueError, "unsupported_parameter"):
                        driver.prepare(identity, encode(bad))
                    driver.launcher.local_model_response.assert_not_called()
                    self.assertEqual(actor.expected, group)
                with patch("tui_session.history_and_prefix_digest", wraps=history_and_prefix_digest) as combined, \
                        patch("tui_messages.history_digest", wraps=history_digest) as repeated:
                    prepared = driver.prepare(identity, encode(request))
                with closing(prepared) as follow:
                    combined.assert_called_once()
                    repeated.assert_not_called()
                    self.assertEqual(json.loads(follow.raw)["messages"][-1]["content"][0],
                                     {**result, "cache_control": {"type": "ephemeral", "ttl": identity["body_policy"]["ttl"]}})
                    self.assertEqual(follow.history, history_digest(request["messages"]))
                    prior_step = actor.step
                    output = pool.submit(list, follow.send({}))
                    try:
                        with actor.changed:
                            self.assertTrue(
                                actor.changed.wait_for(
                                    lambda: actor.step is not prior_step, 2
                                )
                            )
                        self.assertEqual(
                            actor.callback("/results", {"ids": [tool_id]}),
                            {"results": [result]},
                        )
                        with self.assertRaises(ValueError):
                            actor.callback("/results", {"ids": [tool_id]})
                        event = {
                            "turn": "turn",
                            "step": index,
                            "model": request["model"],
                        }
                        actor.callback("/begin", event)
                        group = [{**group[0], "id": next_id}]
                        events = [
                            {"type": "message_start", "message": {}},
                            {
                                "type": "content_block_start",
                                "index": 0,
                                "content_block": group[0],
                            },
                            {"type": "content_block_stop", "index": 0},
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "tool_use"},
                            },
                            {"type": "message_stop"},
                        ]
                        wire = b"".join(b"data: " + encode(e) + b"\n\n" for e in events)
                        response = BytesIO(wire)
                        response.status = 200
                        response.getheader = lambda *_: "text/event-stream"
                        driver.launcher.local_model_response.return_value = response
                        actor.serve_model(Mock(), request)
                        actor.callback("/end", {**event, "reason": "tool_use"})
                        self.assertEqual(b"".join(output.result(2)), wire)
                    finally:
                        if not follow.completed:
                            actor.abort()
            self.assertEqual(driver.launcher.local_model_response.call_count, 2)

    def test_verified_refusal_finishes_before_cli_requests_another_step(self):
        """真实拒答交付完整终帧，普通文本按完整回合收尾，重复回调不增加投递。@return 无。"""
        cases = (("refusal", "refusal", True), ("refusal", None, False), ("end_turn", "end_turn", True))
        for reason, native_reason, has_text in cases:
            with self.subTest(reason=reason, has_text=has_text), closing(self._driver()) as driver, ThreadPoolExecutor(1) as pool:
                driver.launcher = Mock()
                with closing(driver.prepare(self._identity(reason), encode(self._body()))) as handle:
                    actor = handle.actor
                    with patch.object(actor, "start"):
                        output = pool.submit(list, handle.send({}))
                        try:
                            with actor.changed:
                                self.assertTrue(actor.changed.wait_for(lambda: actor.step is not None, 2))
                            turn = {"turn": "test", "step": 0, "model": "chosen"}
                            actor.callback("/begin", turn)
                            with self.assertRaises(ValueError):
                                actor.callback("/end", {**turn, "reason": native_reason})
                            content = [
                                {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": "usage policy [reasoning_extraction]"}},
                                {"type": "content_block_stop", "index": 0},
                            ] if has_text else []
                            events = [
                                {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
                                *content,
                                {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 8}},
                                {"type": "message_stop"},
                            ]
                            wire = b"".join(b"data: " + encode(e) + b"\n\n" for e in events)
                            source = BytesIO(wire)
                            source.status = 200
                            source.getheader = lambda *_: "text/event-stream"
                            driver.launcher.local_model_response.return_value = source
                            marker = f"<system-reminder>\nprompt.submit hook additional context: {actor.guard_text}\n</system-reminder>"
                            native = {**self._body(), "messages": [{"role": "user", "content": [{"type": "text", "text": marker}]}]}
                            actor.serve_model(Mock(), native)
                            with self.assertRaises(ValueError):
                                actor.callback("/end", {**turn, "reason": "max_tokens" if native_reason is None else None})
                            actor.callback("/end", {**turn, "reason": native_reason})
                            self.assertEqual(actor.finished, reason == "refusal")
                            if reason == "refusal":
                                self.assertEqual(b"".join(output.result(2)), wire)
                                with self.assertRaises(ValueError):
                                    actor.callback("/begin", {**turn, "step": 1})
                                retry = Mock()
                                actor.serve_model(retry, native)
                                retry.send_error.assert_called_once_with(409, "No pending model step")
                            actor.callback("/complete", {"turn": "test", "aborted": False})
                            self.assertEqual(b"".join(output.result(2)), wire)
                            self.assertEqual(actor.frame_batch, [])
                        finally:
                            actor.abort()
                self.assertTrue(driver.idle())
                self.assertTrue(actor.completed_normally)
                self.assertEqual(driver.capacity.snapshot().in_use, 0)
                driver.launcher.local_model_response.assert_called_once()

    def test_direct_early_stop_delivers_once_before_late_completion(self):
        """提前结束立即交付，迟到的完成回调不再排队，同一会话下一轮仍可答复。@return 无。"""
        usage = {"input_tokens": 10, "output_tokens": 8}
        with closing(self._driver()) as driver, ThreadPoolExecutor(1) as pool:
            for reason in ("max_tokens", "stop_sequence", "model_context_window_exceeded", "end_turn"):
                with self.subTest(reason=reason), closing(
                    driver.prepare(self._identity("early-stop"), encode(self._body()))
                ) as handle:
                    actor = handle.actor
                    with patch.object(actor, "start"):
                        output = pool.submit(list, handle.send({}))
                        try:
                            with actor.changed:
                                self.assertTrue(actor.changed.wait_for(lambda: actor.step is not None, 2))
                                actor.oauth_file = True
                                actor.direct = DirectModel(actor)
                                actor.direct.started.set()
                                actor.direct.step, actor.direct.http_ok = actor.step, True
                            turn = {"turn": reason, "step": 0, "model": "chosen"}
                            actor.callback("/begin", turn)
                            if reason == "stop_sequence":
                                handle.direct_options = {"stop_sequences": ["结束"]}
                            actor.callback("/direct-chunk", {**turn, "chunk": {"kind": "text", "index": 0, "text": "回答"}})
                            actor.callback("/direct-chunk", {**turn, "chunk": {"kind": "stop", "stopReason": reason,
                                                                               "usage": usage}})
                            actor.callback("/end", {**turn, "reason": reason, "usage": usage, "answer": "回答", "serverTools": 0})
                            complete = {"turn": reason, "aborted": False}
                            if reason == "end_turn":
                                self.assertFalse(actor.finished)
                                actor.callback("/complete", complete)
                            frames = b"".join(output.result(2))
                            # 输出迭代器收到首个末帧就退出。还要检查迟到回调是否又在无人消费的缓冲区留下末帧。
                            actor.callback("/complete", complete)
                            self.assertEqual(actor.frame_batch, [])
                            with self.assertRaises(ValueError):
                                actor.callback("/complete", {**complete, "turn": "其他轮次"})
                            events = [data for _, data in wire_events(BytesIO(frames)) if data is not None]
                            self.assertEqual([e["type"] for e in events].count("message_stop"), 1)
                            self.assertEqual([e["usage"] for e in events if e["type"] == "message_delta"], [usage])
                            reply = MessageJSON(BODY_LIMIT)
                            for event in events:
                                reply.add(event)
                            result = json.loads(reply.finish())
                            self.assertEqual((result["stop_reason"], result["usage"]), (reason, usage))
                            self.assertEqual(result["content"], [{"type": "text", "text": "回答"}])
                        finally:
                            actor.abort()
                self.assertTrue(driver.idle())

    def test_native_agent_summary_preserves_receipt_and_reuses_only_its_own_workspace(self):
        """原生进度使用独立进程和原正文，重复查询复用专属工作区。@return 无。"""
        with closing(self._driver(limit=2, physical=2)) as driver:
            parent_id = self._identity("test-session")
            group = [{"type": "tool_use", "id": "r", "name": "Read", "input": {}}]
            with closing(driver.prepare(parent_id, encode(self._body()))) as parent:
                self._offered(parent, *group)
                answers = [{"type": "tool_result", "tool_use_id": "r", "content": "示例"}]
                history = [*self._body()["messages"], {"role": "assistant", "content": group},
                           {"role": "user", "content": [*answers, {"type": "text", "text": "查询进度"}]}]
                raw = encode({**self._body(), "messages": history})
                def read_summary(agent):
                    private = {**parent_id, "agent_hint": agent, "agent_summary": True}
                    with closing(driver.prepare(private, raw)) as handle:
                        self.assertEqual(handle.kind, "new")
                        self.assertEqual(handle.raw, raw)
                        self.assertIsNot(handle.actor, parent.actor)
                        self.assertEqual(parent.actor.expected, group)
                        self.assertFalse(parent.actor.dead.is_set())
                        return handle.actor.reservation["session_id"]
                first = read_summary("agent-one")
                self.assertEqual(first, read_summary("agent-one"))
                self.assertNotEqual(first, read_summary("agent-two"))
                with self.assertRaises(ValueError):
                    driver.prepare({**parent_id, "agent_summary": True}, raw)

    def test_native_progress_yields_to_receipts_when_hard_limit_is_full(self):
        """物理容量只够原进程时，摘要退避且真回执仍能立刻认领。@return 无。"""
        identity = self._identity("one-slot")
        tool = {"type": "tool_use", "id": "original", "name": "Read", "input": {}}
        result = {"type": "tool_result", "tool_use_id": tool["id"], "content": "完成"}
        body = self._body()
        answer = {**body, "messages": [*body["messages"], {"role": "assistant", "content": [tool]},
                                        {"role": "user", "content": [result]}]}
        with closing(self._driver(limit=1, physical=1)) as driver:
            actor = self._offered(driver.prepare(identity, encode(body)), tool)
            with self.assertRaisesRegex(TimeoutError, "物理进程额度"):
                driver.prepare({**identity, "agent_hint": "agent-one", "agent_summary": True}, encode(answer))
            with closing(driver.prepare(identity, encode(answer))) as handle:
                self.assertIs(handle.actor, actor)
                self.assertEqual(handle.answers, {tool["id"]:result})

    def test_slow_receipt_polls_only_its_current_group(self):
        """分段查询等待原结果，过期编号、并行组和重复回执相互隔离。@return 无。"""
        with closing(self._driver()) as driver, closing(
            driver.prepare(self._identity("slow"), encode(self._body()))
        ) as handle:
            actor = handle.actor
            actor.step = WireStep([])
            actor.expected = [{"type": "tool_use", "id": i} for i in ("a", "b")]
            actor.wait_until = time.monotonic() + 3600
            deadline = actor.wait_until
            with patch("tui_session._RECEIPT_POLL_SECONDS", 0):
                ticket = actor.callback("/results", {"ids": ["a"]})["pending"]
                query = {"ids": ["a"], "ticket": ticket}
                self.assertEqual(actor.callback("/results", query), {"pending": ticket})
                self.assertEqual(actor.wait_until, deadline)
                with self.assertRaises(ValueError):
                    actor.callback("/results", {"ids": ["b"], "ticket": ticket})
                actor.answers = {"a": {"content": "A"}, "b": {"content": "B"}}
                self.assertEqual(actor.callback("/results", query), {"results": [{"content": "A"}]})
                with self.assertRaises(ValueError):
                    actor.callback("/results", query)
                self.assertEqual(actor.callback("/results", {"ids": ["b"]}), {"results": [{"content": "B"}]})
                actor.answers.clear()
                actor.delivered = set()
                # 模拟下一步再次出现同样的 ID，上一轮编号也必须失效。
                actor.receipt_key = b"next-step"
                with self.assertRaises(ValueError):
                    actor.callback("/results", query)
                actor.claim = None
                actor.wait_until = time.monotonic() - 1
                with self.assertRaises(ValueError):
                    actor.callback("/results", {"ids": ["a"]})
                actor.abort()
                with self.assertRaises(ValueError):
                    actor.callback("/results", query)

    def test_duplicate_callback_waiting_for_the_same_receipt_is_rejected(self):
        """同一回执到达前后交错的两个回调只有一个能够交付。@return 无。"""
        with (
            closing(self._driver()) as driver,
            closing(
                driver.prepare(self._identity("race"), encode(self._body()))
            ) as handle,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            actor = handle.actor
            actor.step = WireStep([])
            actor.expected = [{"type": "tool_use", "id": "one"}]
            entered_wait = Event()
            wait = actor.changed.wait

            def observe_wait(timeout):
                entered_wait.set()
                return wait(timeout)

            with patch.object(actor.changed, "wait", side_effect=observe_wait):
                waiting = pool.submit(actor.callback, "/results", {"ids": ["one"]})
                try:
                    self.assertTrue(entered_wait.wait(2))
                    with actor.changed:
                        result = {
                            "type": "tool_result",
                            "tool_use_id": "one",
                            "content": "一次",
                        }
                        actor.answers = {"one": result}
                        self.assertEqual(
                            actor.callback("/results", {"ids": ["one"]}),
                            {"results": [result]},
                        )
                        actor.changed.notify_all()
                    with self.assertRaises(ValueError):
                        waiting.result(2)
                finally:
                    actor.abort()

    def test_real_wire_is_preserved_and_receipts_match_after_cache_moves(self):
        """带真实格式签名、部分工具参数与正文的 SSE 可逐帧交付，续轮仅忽略直接缓存标记迁移。@return 无。"""
        tools = [{"name": "MyTool"}]
        step = WireStep(tools)
        text = "假名🌸" * 4096
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_original",
                    "model": "chosen",
                    "usage": {"input_tokens": 30},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "想"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "signature"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": text},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "tool_use",
                    "id": "t",
                    "name": "MyTool",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '{"arg":'},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '"yes"}'},
            },
            {"type": "content_block_stop", "index": 2},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]
        source = b":keepalive\r\n\r\n" + b"".join(
            b"data: " + encode(e) + b"\r\n\r\n" for e in events
        )
        pieces = []
        for raw, event in wire_events(BytesIO(source)):
            step.observe(event)
            pieces.append(raw)
        self.assertEqual(b"".join(pieces), source)
        self.assertTrue(step.stopped)
        self.assertEqual(len(step.blocks[1]["text"]), 64)
        cached = {"type": "ephemeral", "ttl": "5m"}
        history = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "a", "cache_control": cached}],
            }
        ]
        assistant = {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "想", "signature": "signature"},
                {"type": "text", "text": text},
                {
                    "type": "tool_use",
                    "name": "MyTool",
                    "id": "t",
                    "input": {"arg": "yes"},
                },
            ],
        }
        returned = {
            "type": "tool_result",
            "tool_use_id": "t",
            "content": [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "AA==",
                    },
                }
            ],
            "cache_control": cached,
        }
        continuation = [
            {"role": "user", "content": "a"},
            assistant,
            {"role": "user", "content": [returned]},
            {"role": "system", "content": "尾部系统消息"},
        ]
        self.assertEqual(
            tool_receipts(continuation, history_digest(history), step.blocks),
            {"t": returned},
        )
        assistant["content"][0]["signature"] = "changed"
        with self.assertRaises(ValueError):
            tool_receipts(continuation, history_digest(history), step.blocks)

    def test_valid_history_after_end_turn_starts_without_stealing_tool_results(self):
        """完整旧历史后接新问题可开始新的 TUI；孤立的末尾回执需要原归属。@return 无。"""
        body = self._body()
        body["messages"] += [
            {"role": "assistant", "content": "一"},
            {"role": "user", "content": "二"},
        ]
        with closing(self._driver()) as driver:
            with closing(driver.prepare(self._identity("s"), encode(body))) as handle:
                self.assertEqual(handle.kind, "new")
                self.assertTrue(handle.stream)
                self.assertEqual(handle.raw, encode(body))
            body["messages"][-1]["content"] = [
                {"type": "tool_result", "tool_use_id": "lost", "content": "x"}
            ]
            with self.assertRaises(ValueError):
                driver.prepare(self._identity("s"), encode(body))

    def test_unrelated_native_call_cannot_claim_the_model(self):
        """同模型的辅助标题请求先到也不能占用已经存在的业务预留。@return 无。"""
        body = self._body()
        with (
            closing(self._driver()) as driver,
            closing(driver.prepare(self._identity("x"), encode(body))) as h,
        ):
            actor = h.actor
            actor.step = WireStep([])
            actor.step.native_model = "chosen"
            native = {
                "model": "chosen",
                "stream": True,
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "标题请求"}]}
                ],
            }
            self.assertFalse(actor._main_request(native, h))
            native["messages"][0]["content"][0]["text"] = (
                "标题提示引用片段：" + actor.guard_text
            )
            self.assertFalse(actor._main_request(native, h))
            native["messages"][0]["content"][0]["text"] = (
                "<system-reminder>\nprompt.submit hook additional context: "
                + actor.guard_text
                + "\n</system-reminder>"
            )
            self.assertTrue(actor._main_request(native, h))
            native["messages"][0]["content"][0]["text"] += "\n"
            native["messages"].append(
                {
                    "role": "system",
                    "content": [{"type": "text", "text": "尾部原生上下文"}],
                }
            )
            self.assertTrue(actor._main_request(native, h))
            native["messages"].pop()
            h.kind = "continuation"
            h.answers = {"t": {}}
            actor.delivered = {"t"}
            self.assertFalse(actor._main_request(native, h))
            native["messages"][0]["content"] = [
                {"type": "tool_result", "tool_use_id": "t", "content": "x"}
            ]
            self.assertTrue(actor._main_request(native, h))
            h.kind = "new"

    def test_resumed_user_blocks_bind_the_latest_prompt_and_system_guard(self):
        """恢复失败轮后认领最后一个提示文本块及当前标记。@return 无。"""
        body = self._body()
        with (
            closing(self._driver()) as driver,
            closing(driver.prepare(self._identity("x"), encode(body))) as handle,
        ):
            actor = handle.actor
            actor.step = WireStep([])
            actor.step.native_model = "chosen"
            line = "prompt.submit hook additional context: " + actor.guard_text
            historical = {"type": "text", "text": "失败轮的用户输入\n"}
            prompt = {"type": "text", "text": body["messages"][0]["content"]}
            user = {"role": "user", "content": [historical, prompt]}
            system = {
                "role": "system",
                "content": [{"type": "text", "text": "原生环境\n\n" + line}],
            }
            native = {"model": "chosen", "stream": True, "messages": [user, system]}
            self.assertTrue(actor._main_request(native, handle))
            wrong = {
                "旧轮提示在末尾": [{**user, "content": [prompt, historical]}, system],
                "旧轮标记": [user, {**system, "content": [
                    {"type": "text", "text": "prompt.submit hook additional context: 旧轮"},
                ]}],
                "标记重复": [user, system, system],
                "缺少后续系统标记": [system, user],
            }
            for case, messages in wrong.items():
                with self.subTest(case=case):
                    self.assertFalse(actor._main_request({**native, "messages": messages}, handle))

    def test_current_text_blocks_must_reach_model_request_in_original_order(self):
        """原标记出站或 Mod 改写缺块时，保留本轮发送许可。@return 无。"""
        body = self._body()
        blocks = [{"type": "text", "text": part} for part in ("第一段", "第一段", "第二段")]
        body["messages"][-1]["content"] = blocks
        with closing(self._driver()) as driver:
            driver.managed_oauth = True
            identity = {**self._identity("x"), "native_cold_history": True}
            with closing(driver.prepare(identity, encode(body))) as handle:
                actor = handle.actor
                prompt = actor.callback("/prompt", {"marker": actor.marker})
                self.assertEqual(prompt["blocks"], blocks)
                self.assertEqual(prompt["prompt"], actor.marker)
                actor.step = WireStep([])
                actor.step.native_model = "chosen"
                guard = {"type": "text", "text": "<system-reminder>\nprompt.submit hook additional context: "
                                                   + actor.guard_text + "\n</system-reminder>"}
                user = {"role": "user", "content": [guard, *blocks]}
                native = {"model": "chosen", "stream": True, "messages": [user]}
                self.assertTrue(actor._main_request(native, handle))
                user["content"] = [guard, *reversed(blocks)]
                self.assertFalse(actor._main_request(native, handle))
                user["content"] = [guard, blocks[0], {"type": "text", "text": actor.marker}]
                self.assertFalse(actor._main_request(native, handle))

    def test_local_model_string_user_owns_only_its_trailing_system_guard(self):
        """DeepSeek 合并系统梯段时，用户正文、原生模型和独立随机标记行须同时匹配。@return 无。"""
        body = self._body()
        with (
            closing(self._driver()) as driver,
            closing(driver.prepare(self._identity("x"), encode(body))) as h,
        ):
            actor = h.actor
            actor.step = WireStep([])
            actor.step.native_model = "deepseek-flash"
            line = "prompt.submit hook additional context: " + actor.guard_text
            user = {"role": "user", "content": body["messages"][0]["content"]}
            system = {
                "role": "system",
                "content": [
                    {"type": "text", "text": "本轮上下文\n\n" + line + "\n\n日期"}
                ],
            }
            wire = {
                "model": "deepseek-flash",
                "stream": True,
                "messages": [user, system],
            }
            self.assertTrue(actor._main_request(wire, h))
            for wrong in (
                [{**user, "content": "辅助标题"}, system],
                [system, user],
                [user, {"role": "assistant", "content": []}, system],
                [
                    user,
                    {
                        "role": "system",
                        "content": [{"type": "text", "text": "引用：" + line}],
                    },
                ],
                [user, system, system],
            ):
                with self.subTest(rows=len(wrong)):
                    self.assertFalse(
                        actor._main_request({**wire, "messages": wrong}, h)
                    )
            self.assertFalse(actor._main_request({**wire, "model": "其他模型"}, h))

    def test_direct_known_signature_is_repaired_before_first_cli_offer(self):
        """冷导入和热续轮在首次认领前取得降级历史，许可核对同一份原生参数。@return 无。"""
        session = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
        identity = {**self._identity(session), "input_format": "claude_code", "cli_version": "2.1.293",
                    "receipt_fork_session_protocol": True, "reservation_id": "known-repair"}
        root = {**self._body(), "thinking": {"type": "adaptive"},
                "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
                "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                "metadata": {"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})}}
        thought = {"type": "thinking", "thinking": "合成历史", "signature": "synthetic"}
        tool = {"type": "tool_use", "id": "toolu_known", "name": "Read", "input": {}}
        result = {"type": "tool_result", "tool_use_id": tool["id"], "content": "已读"}
        root["messages"] = [*root["messages"], {"role": "assistant", "content": [thought]},
                            {"role": "user", "content": "继续"}]
        for live in (False, True):
            with self.subTest(live=live), closing(self._driver()) as driver, ThreadPoolExecutor(1) as pool:
                driver.managed_oauth = driver.direct_mode = True
                driver.launcher = SimpleNamespace(session_paths=Mock(return_value=(Path("/native/fixture"), None)),
                    publish_oauth_file=Mock(), clear_oauth_file=Mock(),
                    direct_proxy=Mock(return_value="socks5h://192.0.2.8:1090"))
                if live:
                    warm = self._offered(driver.prepare(identity, encode(root)), tool)
                    warm.oauth_file = True
                    messages = [*root["messages"], {"role": "assistant", "content": [tool]},
                                {"role": "user", "content": [result]}]
                else:
                    messages = root["messages"]
                repaired = list(messages)
                repaired[1] = {"role": "assistant", "content": [{"type": "text", "text": thought["thinking"]}]}
                with closing(driver.prepare({**identity, "continuation_only": live},
                                            encode({**root, "messages": messages}))) as handle:
                    actor = handle.actor
                    self.assertEqual(handle.kind, "continuation" if live else "new")
                    prior_step = actor.step
                    handle.signature_known = True
                    handle.signature_exchange = Mock(return_value=(encode({"messages": repaired}), None))
                    oauth = {"access_token": "fixture", "expires_at": identity["deadline_unix_ms"]}
                    with patch.object(actor, "start"), closing(handle.send({"oauth_file": oauth})) as events:
                        first = pool.submit(next, events)
                        try:
                            with actor.changed:
                                self.assertTrue(actor.changed.wait_for(lambda: actor.step is not prior_step, 2))
                            if live:
                                actor.callback("/results", {"ids": [tool["id"]]})
                            else:
                                actor.callback("/prompt", {"marker": actor.marker})
                            scope = {"turn": "known", "step": 0}
                            options = actor.callback("/begin", {**scope, "model": root["model"]})["modelOptions"]
                            self.assertEqual(options["messages"], repaired)
                            self.assertEqual(options["thinking"], root["thinking"])
                            handle.signature_exchange.assert_called_once_with(encode({"messages": messages}))
                            actor.direct.started.set()
                            actor.direct.authorize_turn(scope)
                            body = {**root, **options}
                            with self.assertRaises(DirectRejected):
                                actor.direct.transport("/transport/offer", {
                                    "url": MODEL_PATHS[0], "body": encode({**body, "messages": messages}).decode()})
                            ticket = actor.direct.transport("/transport/offer", {
                                "url": MODEL_PATHS[0], "body": encode(body).decode()})
                            actor.direct.transport("/transport/status", {**ticket, "status": 200, "streaming": True})
                            self.assertEqual(first.result(2), b": upstream ready\n\n")
                            self.assertIsNone(handle.repair_attempt_id)
                        finally:
                            actor.abort()
                            if not first.done():
                                try:
                                    first.result(2)
                                except ModelResponseError:
                                    pass

    def test_direct_known_api_receipt_uses_native_tool_names(self):
        """普通 API 的热续历史由修复结果生成，并沿用 CLI 的工具前缀。@return 无。"""
        identity = {**self._identity("known-api"), "native_cold_history": True}
        root = {**self._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
        thought = {"type": "redacted_thinking", "data": "synthetic"}
        tool = {"type": "tool_use", "id": "toolu_known", "name": "Read", "input": {}}
        result = {"type": "tool_result", "tool_use_id": tool["id"], "content": "已读"}
        answer = {"role": "user", "content": [result]}
        messages = [*root["messages"], {"role": "assistant", "content": [thought, tool]}, answer]
        repaired = [*root["messages"], {"role": "assistant", "content": [tool]}, answer]
        with closing(self._driver()) as driver:
            driver.managed_oauth = driver.direct_mode = True
            self._offered(driver.prepare(identity, encode(root)), thought, tool)
            with closing(driver.prepare({**identity, "continuation_only": True},
                                        encode({**root, "messages": messages}))) as handle:
                self.assertNotIn("messages", handle.direct_options)
                handle.signature_known = True
                handle.signature_exchange = Mock(return_value=(encode({"messages": repaired}), None))
                with closing(handle.send({})):
                    handle.signature_exchange.assert_called_once_with(handle.raw)
                    self.assertEqual(handle.direct_options["messages"], [
                        *root["messages"], {"role": "assistant", "content": [{**tool, "name": "mcp__flower__Read"}]}, answer])

    def test_signature_repair_sends_twice_in_one_claimed_native_step(self):
        """签名拒绝由原步骤恢复，同一请求的原生回调只认领一次。@return 无。"""
        events = [
            {"type": "message_start", "message": {}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        wire = b"".join(b"data: " + encode(event) + b"\n\n" for event in events)
        response = BytesIO(wire)
        response.status = 200
        response.getheader = lambda _name, _default=None: "text/event-stream"
        first = ModelResponseError(
            400,
            encode({"error": {"type": "invalid_request_error", "message": "Invalid signature in thinking block"}}),
            source="local_provider_http", complete=True,
        )
        self.assertIsNotNone(first.signature_evidence)
        with closing(self._driver()) as driver, ThreadPoolExecutor(1) as pool:
            driver.launcher = Mock()
            driver.launcher.local_model_response.side_effect = [first, response]
            request = {**self._body(), "thinking": {"type": "adaptive"}}
            repaired = encode(self._body())
            with closing(driver.prepare(self._identity("repair"), encode(request))) as handle:
                actor = handle.actor
                admitted = Mock(return_value=(repaired, "714b32be-b08a-464a-bae9-83cce37cd225"))
                handle.signature_exchange = admitted
                with patch.object(actor, "start") as start:
                    output = pool.submit(list, handle.send({}))
                    try:
                        with actor.changed:
                            self.assertTrue(actor.changed.wait_for(lambda: actor.step is not None, 2))
                        step = actor.step
                        turn = {"turn": "repair", "step": 0, "model": "chosen"}
                        actor.callback("/begin", turn)
                        marker = f"<system-reminder>\nprompt.submit hook additional context: {actor.guard_text}\n</system-reminder>"
                        native = {**request, "messages": [{"role": "user", "content": [{"type": "text", "text": marker}]}]}
                        actor.serve_model(Mock(headers={}), native)
                        duplicate = Mock(headers={})
                        actor.serve_model(duplicate, native)
                        duplicate.send_error.assert_called_once_with(409, "No pending model step")
                        self.assertIs(actor.step, step)
                        self.assertTrue(step.claimed)
                        self.assertEqual(handle.repair_attempt_id, "714b32be-b08a-464a-bae9-83cce37cd225")
                        start.assert_called_once()
                        calls = driver.launcher.local_model_response.call_args_list
                        self.assertEqual(len(calls), 2)
                        admitted.assert_called_once_with(calls[0].args[0], first)
                        self.assertEqual(calls[1].args[0], repaired)
                        actor.callback("/end", {**turn, "reason": "end_turn"})
                        actor.callback("/complete", {"turn": turn["turn"], "aborted": False})
                        self.assertEqual(b"".join(output.result(2)), wire)
                    finally:
                        actor.abort()

    def test_http_model_error_keeps_status_and_messages_fields(self):
        """首帧前转交上游错误，保留状态和公开字段。@return 无。"""
        err = ModelResponseError(
            429,
            encode(
                {
                    "error": {
                        "type": "rate_limit_error",
                        "message": "稍后再试",
                        "internal": "meta",
                    }
                }
            ),
        )
        self.assertEqual(err.status, 429)
        self.assertEqual(
            json.loads(err.body),
            {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": "稍后再试"},
            },
        )

    def test_standard_http_error_metadata_requires_complete_provider_response(self):
        """按错误来源与完整性筛选公开字段，保留私有分类字段。@return 无。"""
        detail = {"error_code": "synthetic_parameter", "internal": "private"}
        error = {"type": "invalid_request_error", "message": "合成拒绝", "details": detail, "code": "private_code"}
        payload = {"type": "error", "request_id": "req_01Synthetic", "error": error}
        for source, status, complete, allowed in (
            ("managed_oauth_http", 400, True, True), ("local_provider_http", 429, True, True),
            ("managed_oauth_http", 400, False, False), ("managed_oauth_http", 302, True, False),
            ("tui_cli_input_guard", 422, True, False),
        ):
            with self.subTest(source=source, status=status, complete=complete):
                response = ModelResponseError(status, encode(payload), source=source, complete=complete)
                public = {"type": "error", "error": {"type": error["type"], "message": error["message"]}}
                if allowed:
                    public["request_id"] = payload["request_id"]
                    public["error"]["details"] = {"error_code": detail["error_code"]}
                self.assertEqual(json.loads(response.body), public)
                self.assertEqual(json.loads(response.private_body),
                                 {**public, "error": {**public["error"], "code": "private_code"}})

    def test_continuation_rejects_dead_or_unexpected_without_409_lock_while_guarding_live_claims(self):
        """区分死进程/无等待回执与真并发在途认领，防止 502 后 409 死锁且严守并发防重。@return 无。"""
        call = {"type": "tool_use", "id": "tool_502", "name": "Read", "input": {"file_path": "a.txt"}}
        body = {**self._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
        follow = json.loads(self._returning(body, [call], call["id"]))
        distinct_follow = json.loads(self._returning(body, [call], call["id"]))
        distinct_follow["messages"][-1]["content"][0]["content"] = "另一独立分支结果"

        def make_driver(session):
            driver = self._driver(2)
            driver.managed_oauth = driver.direct_mode = True
            identity = {**self._identity(session), "native_cold_history": True,
                        "receipt_fork_session_protocol": True}
            continuation = {**identity, "continuation_only": True}
            actor = self._offered(driver.prepare(identity, encode(body)), call)
            return driver, identity, continuation, actor

        def trigger_during_handoff(driver, actor, continuation, raw, mutate):
            """在续轮交接等待窗口中注入状态切换，覆盖 _retire 尚未删表前的竞态。@return 抛出的拒绝异常。"""
            entered = Event()
            original_wait = actor.changed.wait

            def observe_wait(timeout):
                entered.set()
                return original_wait(timeout)

            with ThreadPoolExecutor(max_workers=1) as pool, patch.object(
                actor.changed, "wait", side_effect=observe_wait
            ):
                pending = pool.submit(driver.prepare, continuation, raw)
                self.assertTrue(entered.wait(2))
                with actor.changed:
                    mutate()
                    actor.changed.notify_all()
                with self.assertRaises(InputRejection) as rejected:
                    pending.result(2)
                return rejected.exception

        # 1. 原进程已死且无在途认领（如 502 断链后退场但 _retire 尚未删表）-> ACTOR_MISSING（允许网关分叉解除 409）
        driver, _, continuation, actor = make_driver("dead-unclaimed-case")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))
            self.assertIs(actor.claim, prior)
            self.assertFalse(prior.sent)

            def kill_and_release():
                actor.claim = None
                actor.dead.set()

            err = trigger_during_handoff(driver, actor, continuation, encode(follow), kill_and_release)
            self.assertEqual(err.code, "tool_history_changed")
            self.assertIs(err.detail, ToolHistoryChangeDetail.ACTOR_MISSING)

        # 2. 原进程已死且残留未 send 的死亡预留（actor.dead 已置位后 send 必失败）-> ACTOR_MISSING
        driver, _, continuation, actor = make_driver("dead-unsent-claim")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))
            err = trigger_during_handoff(driver, actor, continuation, encode(follow), actor.dead.set)
            self.assertEqual(err.code, "tool_history_changed")
            self.assertIs(err.detail, ToolHistoryChangeDetail.ACTOR_MISSING)
            with self.assertRaises(ValueError):
                prior.send({})

        # 3. 原进程已死且无认领，但检查点已记录新工具派发（tool_started）-> 仍严格报 outstanding_tool 防重
        driver, _, continuation, actor = make_driver("dead-outstanding-tool")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))
            driver.checkpoints.submit(
                actor.identity, actor.receipt_revision, _receipt_request(follow, continuation), False
            )
            driver.checkpoints.new_tool(actor.identity, actor.receipt_revision)

            def kill_after_new_tool():
                actor.claim = None
                actor.dead.set()

            err = trigger_during_handoff(driver, actor, continuation, encode(follow), kill_after_new_tool)
            self.assertEqual(err.code, "outstanding_tool")
            self.assertIsNone(err.detail)

        # 4. 原进程存活、无在途认领且未等待任何回执（actor.expected is None）-> RECEIPT_MISMATCH
        driver, _, continuation, actor = make_driver("alive-no-expected")
        with closing(driver):
            actor.expected = None
            with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                driver.prepare(continuation, encode(follow))
            self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.RECEIPT_MISMATCH)
            # 非可导入路径保持原有 ValueError 兼容行为。
            with self.assertRaises(ValueError):
                driver.prepare({**continuation, "receipt_fork_session_protocol": False}, encode(follow))

        # 5a. 真并发：原进程存活且存在未 send 的在途预留（prepare->send 窗口）-> 必须保持 ACTOR_DEAD_OR_CLAIMED（409）
        driver, _, continuation, actor = make_driver("live-unsent-claim")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))
            actor.finished = False
            try:
                with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                    driver.prepare(continuation, encode(follow))
                self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.ACTOR_DEAD_OR_CLAIMED)
            finally:
                prior.close()

        # 5b. 真并发：同请求在交接等待窗口中刚刚进入 sent=True -> 必须保持 ACTOR_DEAD_OR_CLAIMED（409）
        driver, _, continuation, actor = make_driver("live-same-sent-claim")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))

            def start_same_send():
                prior.sent = True
                actor.finished = False

            try:
                err = trigger_during_handoff(driver, actor, continuation, encode(follow), start_same_send)
                self.assertEqual(err.code, "tool_history_changed")
                self.assertIs(err.detail, ToolHistoryChangeDetail.ACTOR_DEAD_OR_CLAIMED)
            finally:
                actor.claim = None

        # 5c. 保守防重：原进程已死但同请求的已发送认领尚未释放 -> 仍保持 ACTOR_DEAD_OR_CLAIMED（409）
        driver, _, continuation, actor = make_driver("dead-same-sent-claim")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))

            def die_while_sent_claim_held():
                prior.sent = True
                actor.dead.set()

            try:
                err = trigger_during_handoff(driver, actor, continuation, encode(follow), die_while_sent_claim_held)
                self.assertEqual(err.code, "tool_history_changed")
                self.assertIs(err.detail, ToolHistoryChangeDetail.ACTOR_DEAD_OR_CLAIMED)
            finally:
                actor.claim = None

        # 5d. 不同请求已在途发送 -> 仍保持 DISTINCT_RECEIPT（放行独立分叉）
        driver, _, continuation, actor = make_driver("live-distinct-sent-claim")
        with closing(driver):
            prior = driver.prepare(continuation, encode(follow))
            prior.sent = True
            actor.finished = False
            try:
                with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                    driver.prepare(continuation, encode(distinct_follow))
                self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.DISTINCT_RECEIPT)
            finally:
                actor.claim = None

    def test_native_cc_launch_env_keeps_system_cache_and_ordinary_api_disables_it(self):
        """验证启动环境变量：native_cc 预算内不设 DISABLE_PROMPT_CACHING，超预算与普通 API 保持设为 1。@return 无。"""
        long = {"type": "ephemeral", "ttl": "1h"}
        native_id = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
        tool = {"name": "Read", "description": "读取文件", "input_schema": {"type": "object"}}
        native_system = [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345;"},
            {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude.", "cache_control": long},
            {"type": "text", "text": "主会话系统指令正文。", "cache_control": long},
        ]
        native_metadata = {"user_id": json.dumps({"session_id": native_id, "account_uuid": "", "device_id": "a" * 64})}
        away_body = {
            **self._body(),
            "system": native_system,
            "tools": [tool],
            "metadata": native_metadata,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "历史问题", "cache_control": long}]},
                {"role": "assistant", "content": [{"type": "text", "text": "历史答复"}]},
                {"role": "user", "content": [{"type": "text", "text": "away_summary 截断摘要"}]},
            ],
        }
        overflow_body = {
            **away_body,
            "tools": [{**tool, "cache_control": long}],
            "messages": [
                *away_body["messages"][:-1],
                {"role": "user", "content": [{"type": "text", "text": "当前问题", "cache_control": long}]},
            ],
        }
        ordinary_body = {
            **self._body(),
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "普通显式历史", "cache_control": long}]},
                {"role": "assistant", "content": "已记录上一轮"},
                {"role": "user", "content": "普通新问题"},
            ],
        }

        def capture_launch_env(identity, body):
            captured = {}
            with TemporaryDirectory() as directory:
                root = Path(directory)
                home, mod = root / "home", root / "mod"
                (home / ".claude").mkdir(parents=True)
                (home / "tmp").mkdir(parents=True)

                class _Launcher:
                    def session_paths(self, _command):
                        return home, mod

                    def launch_session(self, _reservation, _command, **kwargs):
                        captured.update(kwargs["environment"])
                        raise RuntimeError("captured-env")

                driver = SessionDriver(
                    {"max_reservations": 2},
                    _Launcher(),
                    TuiCapacity(1, budget_bytes=10, fixed_reserve_bytes=0, per_process_reserve_bytes=1, max_waiters=1),
                )
                driver.managed_oauth = driver.direct_mode = True
                with closing(driver), closing(driver.prepare(identity, encode(body))) as handle:
                    handle.actor._monitor({"session_id": identity["session_id"]})
            return captured

        cc_identity = {
            **self._identity("away-summary"),
            "input_format": "claude_code",
            "body_policy": {"sub2api": False, "adaptive": False, "ttl": "off"},
        }
        away_env = capture_launch_env(cc_identity, away_body)
        self.assertNotIn("DISABLE_PROMPT_CACHING", away_env)
        self.assertEqual(away_env.get("CLAUDE_CODE_PROMPT_CACHE_TTL"), "1h")

        overflow_env = capture_launch_env({**cc_identity, "session_id": "overflow-cc"}, overflow_body)
        self.assertEqual(overflow_env.get("DISABLE_PROMPT_CACHING"), "1")
        self.assertEqual(overflow_env.get("CLAUDE_CODE_PROMPT_CACHE_TTL"), "1h")

        ordinary_identity = {
            **self._identity("ordinary-explicit"),
            "native_cold_history": True,
            "body_policy": {"sub2api": False, "adaptive": False, "ttl": "off"},
        }
        ordinary_env = capture_launch_env(ordinary_identity, ordinary_body)
        self.assertEqual(ordinary_env.get("DISABLE_PROMPT_CACHING"), "1")
        self.assertEqual(ordinary_env.get("CLAUDE_CODE_PROMPT_CACHE_TTL"), "1h")

    def test_native_cc_continuation_retires_to_disable_auto_cache_when_breakpoints_exceed_budget(self):
        """native_cc 续轮在预算内复用活跃进程；续轮增至超 4 断点时退场冷恢复为禁用自动缓存。@return 无。"""
        long = {"type": "ephemeral", "ttl": "1h"}
        native_id = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
        tool = {"name": "Read", "description": "读取文件", "input_schema": {"type": "object"}}
        call = {"type": "tool_use", "id": "toolu_read_1", "name": "Read", "input": {"file_path": "/tmp/a"}}
        receipt = {"type": "tool_result", "tool_use_id": "toolu_read_1", "content": "ok"}
        native_system = [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345;"},
            {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude.", "cache_control": long},
            {"type": "text", "text": "主会话系统指令正文。", "cache_control": long},
        ]
        native_metadata = {"user_id": json.dumps({"session_id": native_id, "account_uuid": "", "device_id": "a" * 64})}

        def setup_live(session_name, tools):
            driver = self._driver(limit=2)
            driver.managed_oauth = driver.direct_mode = True
            identity = {
                **self._identity(session_name),
                "input_format": "claude_code",
                "receipt_fork_session_protocol": True,
                "body_policy": {"sub2api": False, "adaptive": False, "ttl": "1h"},
            }
            turn1 = {
                **self._body(),
                "system": native_system,
                "tools": tools,
                "metadata": native_metadata,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "第一轮", "cache_control": long}]}],
            }
            handle1 = driver.prepare(identity, encode(turn1))
            actor = self._offered(handle1, call)
            self.assertFalse(actor.cold_history.explicit_cache())
            return driver, identity, turn1, actor

        # 1. 常规 CC 续轮：tools=0、messages=2（2+2=4 <= 4），复用原活跃进程
        driver, identity, turn1, actor = setup_live("native-cont-reuse", [tool])
        with closing(driver):
            turn2_ok = {
                **turn1,
                "messages": [
                    *turn1["messages"],
                    {"role": "assistant", "content": [call]},
                    {"role": "user", "content": [{**receipt, "cache_control": long}]},
                ],
            }
            with closing(driver.prepare({**identity, "continuation_only": True}, encode(turn2_ok))) as handle2:
                self.assertEqual(handle2.kind, "continuation")
                self.assertIs(handle2.actor, actor)

        # 2. 边界续轮：tools=1(1h) 且首轮 messages=1(1h) -> 续轮 messages 升至 2(1h) 使总断点达 1+2+2=5>4，
        #    触发原活跃进程退场并冷恢复为 explicit_cache=True 的新进程
        driver, identity, turn1, actor = setup_live("native-cont-overflow", [{**tool, "cache_control": long}])
        with closing(driver):
            original_abort = actor.abort

            def abort_and_retire(*args, **kwargs):
                original_abort(*args, **kwargs)
                driver._retire(actor)

            actor.abort = abort_and_retire
            turn2_overflow = {
                **turn1,
                "messages": [
                    *turn1["messages"],
                    {"role": "assistant", "content": [call]},
                    {"role": "user", "content": [{**receipt, "cache_control": long}]},
                ],
            }
            with closing(driver.prepare({**identity, "continuation_only": True}, encode(turn2_overflow))) as handle2:
                self.assertEqual(handle2.kind, "recovered")
                self.assertIsNot(handle2.actor, actor)
                self.assertTrue(actor.dead.is_set())
                self.assertTrue(handle2.actor.cold_history.explicit_cache())


if __name__ == "__main__":
    unittest.main()
