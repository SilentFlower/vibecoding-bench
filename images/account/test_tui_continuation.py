"""验证原组续轮、大回调交付和失败阶段的通用恢复。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, redirect_stderr
from copy import deepcopy
from io import BytesIO, StringIO
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import test_tui_session
from tui_cold_history import ColdHistory
from tui_messages import ModelResponseError, WireStep, encode, history_digest, receipt_snapshot
from tui_input_policy import InputRejection, ToolHistoryChangeDetail
from tui_reconnect import ReceiptCheckpoints
from tui_session import _Callback, _callback_failure_reason, _receipt_request, _receipt_retry


class ContinuationTests(unittest.TestCase):
    """复用原会话夹具核对输入与实际提交归属。"""

    def test_ordinary_documents_and_server_declarations_keep_tool_receipt(self):
        """普通文档和额外可选声明在热回填及原修订冷回填中保持可用。@return 无。"""
        fixture = test_tui_session.SessionTests()
        identity = {**fixture._identity("ordinary"), "native_cold_history": True, "receipt_fork_session_protocol": True}
        echo = {"name": "Echo", "input_schema": {"type": "object"}}
        sources = [
            {"type": "text", "media_type": "text/plain", "data": "合成文档"},
            {"type": "base64", "media_type": "application/pdf", "data": "JVBERg=="},
            {"type": "url", "media_type": "application/pdf", "url": "https://files.example.test/test.pdf"},
        ]
        expected = ["合成文档", "[attachment application/pdf]",
                    "[attachment application/pdf: https://files.example.test/test.pdf]"]
        docs = [{"type": "document", "source": source} for source in sources]
        docs[1]["cache_control"] = {"type": "ephemeral"}
        body = {**fixture._body(), "tools": [echo], "messages": [
            {"role": "user", "content": "开始"},
            {"role": "assistant", "content": "收到"},
            {"role": "user", "content": [{"type": "text", "text": "继续"}, *docs]},
        ]}
        tool = {"type": "tool_use", "id": "original", "name": "Echo", "input": {"value": 1}}
        server_declarations = [
            {"type": "web_fetch_20250910", "name": "web_fetch"},
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "mcp_toolset", "name": "remote_tools"},
        ]
        for cold in (False, True):
            with self.subTest(cold=cold), closing(fixture._driver()) as driver:
                driver.direct_mode = driver.managed_oauth = True
                opening = driver.prepare(identity, encode(body))
                projected = opening.direct_options["messages"][-1]["content"]
                self.assertEqual([b["text"] for b in projected], ["继续", *expected])
                self.assertEqual(projected[2]["cache_control"], {"type": "ephemeral"})
                parent = fixture._offered(opening, tool)
                revision = parent.receipt_revision
                if cold:
                    with parent.changed:
                        self.assertTrue(parent._retire_waiting_receipt())
                    driver._retire(parent)
                receipt = json.loads(fixture._returning(body, [tool], "original"))
                receipt["tools"] = [server_declarations[0], echo, *server_declarations[1:]]
                receipt["mcp_servers"] = [{"type": "url", "url": "https://mcp.example.test",
                                          "name": "remote_tools", "authorization_token": "synthetic-token"}]
                continuation = {**identity, "continuation_only": True}
                with self.assertRaisesRegex(InputRejection, "invalid_parameter"):
                    driver.prepare(continuation, encode({**receipt, "tool_choice": {"type": "tool", "name": "web_fetch"}}))
                changed = deepcopy(receipt)
                changed["messages"][2]["content"][2]["source"]["data"] = "JVBERi0x"
                with self.assertRaisesRegex(InputRejection, "tool_history_changed") as independent:
                    driver.prepare(continuation, encode(changed))
                self.assertIs(independent.exception.detail, ToolHistoryChangeDetail.RECEIPT_MISMATCH)
                with closing(driver.prepare(continuation, encode(receipt))) as returned:
                    self.assertEqual(returned.kind, "recovered" if cold else "continuation")
                    self.assertEqual(returned.actor.receipt_revision, revision)
                    self.assertEqual(returned.tools, [echo])
                    self.assertEqual(set(returned.answers), {"original"})
                    self.assertNotIn("mcp_servers", json.loads(returned.raw))
                    self.assertEqual(returned.direct_options["messages"][-1], receipt["messages"][-1])
                    self.assertEqual(returned.direct_options["messages"][2]["content"], projected)

    def _compacted_receipts(self, driver):
        fixture = test_tui_session.SessionTests()
        driver.managed_oauth = driver.direct_mode = True
        session = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
        identity = {**fixture._identity(session), "input_format": "claude_code", "receipt_fork_session_protocol": True}
        body = {**fixture._body(),
                "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                "metadata": {"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})},
                "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
        earlier = {"type": "tool_use", "id": "earlier", "name": "Read", "input": {"file_path": "note.txt"}}
        root = body["messages"]
        body["messages"] = [*root, {"role": "assistant", "content": [earlier]}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": earlier["id"], "content": "旧结果"},
            {"type": "text", "text": "再读取两张合成图片。"},
        ]}]
        calls = [{"type": "tool_use", "id": f"image_{index}", "name": "Read", "input": {"file_path": f"{index}.png"}}
                 for index in range(2)]
        old = fixture._offered(driver.prepare(identity, encode(body)), *calls)
        scope = old.identity[:5]
        # 会话主档另有已提交的旧检查点，原工具由同会话的独立进程发出。
        revision = driver.checkpoints.offer(scope, session, history_digest(root), [receipt_snapshot(earlier)], 60)
        self.assertTrue(driver.checkpoints.submit(scope, revision, "earlier-request", False))
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                 "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="}}
        tail = [{"role": "assistant", "content": calls}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call["id"], "content": [image]} for call in calls
        ]}, {"role": "system", "content": "图像补充说明"}]
        compressed = {**body, "messages": [{"role": "user", "content": "此前对话的压缩摘要。"}, *tail]}
        original = {**body, "messages": [*body["messages"], *tail]}
        return identity, old, original, compressed

    def test_compacted_receipts_route_around_unrelated_checkpoint(self):
        """工具归属已核对时，压缩前缀走完整历史续轮。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with closing(fixture._driver(2)) as driver:
            identity, old, original, compressed = self._compacted_receipts(driver)
            continuation = {**identity, "continuation_only": True}
            with closing(driver.prepare(continuation, encode(original))) as handle:
                self.assertIs(handle.actor, old)
            with self.assertRaises(InputRejection) as independent:
                driver.prepare(continuation, encode(compressed))
            self.assertEqual(independent.exception.code, "tool_history_changed")
            self.assertIs(independent.exception.detail, ToolHistoryChangeDetail.REWRITTEN_RECEIPT)

            wrong = deepcopy(compressed)
            wrong["messages"][1]["content"][0]["input"]["file_path"] = "other.png"
            with self.assertRaisesRegex(InputRejection, "^tool_history_changed$"):
                driver.prepare(continuation, encode(wrong))
            self.assertFalse(old.dead.is_set())
            with closing(driver.prepare(identity, encode(wrong))) as independent:
                self.assertEqual(independent.kind, "new")
                self.assertEqual(independent.direct_options["messages"], wrong["messages"])

            with closing(driver.prepare(identity, encode(compressed))) as cancelled:
                self.assertEqual(cancelled.kind, "new")
            self.assertFalse(old.dead.is_set())
            next_call = {"type": "tool_use", "id": "new_read", "name": "Read", "input": {"file_path": "next.txt"}}
            handle = driver.prepare(identity, encode(compressed))
            self.assertEqual(handle.direct_options["messages"], compressed["messages"])
            new = fixture._offered(handle, next_call)
            self.assertTrue(old.dead.is_set())
            result = {"type": "tool_result", "tool_use_id": next_call["id"], "content": "新结果"}
            follow = {**compressed, "messages": [*compressed["messages"],
                      {"role": "assistant", "content": [next_call]}, {"role": "user", "content": [result]}]}
            with closing(driver.prepare(continuation, encode(follow))) as handle:
                self.assertIs(handle.actor, new)
                self.assertEqual(handle.answers, {next_call["id"]: result})

    def test_interrupted_receipt_reports_its_own_history_change(self):
        """已提交的恢复中断后，原轮拒绝保留回执消费原因。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with closing(fixture._driver(2)) as driver:
            identity, actor, original, _ = self._compacted_receipts(driver)
            continuation = {**identity, "continuation_only": True}
            key, revision = actor.identity, actor.receipt_revision
            request = _receipt_request(original, continuation)
            attempt = "synthetic-interrupted-attempt"
            self.assertTrue(driver.checkpoints.submit(key, revision, request, True, attempt_id=attempt))
            self.assertTrue(driver.checkpoints.finish_recovery(key, revision, attempt, request))
            with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                driver.prepare(continuation, encode(original))
            self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.INTERRUPTED_RECEIPT)

    def test_question_after_interrupted_tool_uses_closed_history(self):
        """旧结果已提交且下一工具未收尾时，新增用户问题沿已核验历史独立生成。@return 无。"""
        fixture = test_tui_session.SessionTests()
        session = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
        identity = {**fixture._identity(session), "input_format": "claude_code", "receipt_fork_session_protocol": True}
        continuation = {**identity, "continuation_only": True}
        body = {**fixture._body(),
                "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                "metadata": {"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})},
                "tools": [{"name": "Bash", "input_schema": {"type": "object"}}]}
        call = {"type": "tool_use", "id": "old_bash", "name": "Bash", "input": {"command": "true"}}
        original = json.loads(fixture._returning(body, [call], call["id"]))
        question = {"type": "text", "text": "继续"}
        submitted = deepcopy(original)
        submitted["messages"][-1]["content"].append({"type": "text", "text": "原指令"})
        with TemporaryDirectory() as storage, closing(fixture._driver()) as driver:
            driver.managed_oauth = driver.direct_mode = True
            driver.checkpoints = ReceiptCheckpoints(storage)
            actor = fixture._offered(driver.prepare(identity, encode(body)), call)
            key, revision = actor.identity, actor.receipt_revision
            self.assertTrue(driver.checkpoints.submit(key, revision, _receipt_request(submitted, continuation), False))
            step = WireStep([{"name": "Bash"}])
            step.observe({"type": "message_start", "message": {}})
            actor._observe(step, {"type": "content_block_start", "index": 0, "content_block":
                                  {**call, "id": "interrupted_bash", "input": {}}})
            actor.abort()
            driver._retire(actor)
            same_message = deepcopy(original)
            same_message["messages"][-1]["content"].append(question)
            separate_message = {**original, "messages": [*original["messages"], {"role": "user", "content": [question]}]}
            for follow in (same_message, separate_message):
                with self.subTest(messages=len(follow["messages"])):
                    with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                        driver.prepare(continuation, encode(follow))
                    self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.INTERRUPTED_RECEIPT)
                    with closing(driver.prepare(identity, encode(follow))) as branch:
                        self.assertEqual(branch.kind, "new")
                        self.assertNotEqual(branch.actor.identity, key)
                        self.assertEqual(branch.actor.cold_history.submitted_prompt(), "继续")
                        history = branch.actor.cold_history.history
                        self.assertEqual(history[-1]["content"], original["messages"][-1]["content"])

            rewritten = deepcopy(same_message)
            rewritten["messages"][-2]["content"][0]["input"]["command"] = "false"
            reminder = deepcopy(original)
            reminder["messages"][-1]["content"].append({"type": "text", "text": "<system-reminder>提示</system-reminder>"})
            for replay in (original, submitted, rewritten, reminder):
                with self.assertRaisesRegex(InputRejection, "^outstanding_tool$"):
                    driver.prepare(continuation, encode(replay))
            self.assertEqual(driver.checkpoints.find(key, for_fork=True)[4], revision)

            other = (*key[:5], "earlier-branch")
            earlier_call = {**call, "id": "earlier_bash"}
            earlier = driver.checkpoints.offer(other, "earlier-storage", "earlier-history", [earlier_call], 60,
                                               agent_scope=key[:5])
            self.assertTrue(driver.checkpoints.submit(other, earlier, "earlier-request", False))
            driver.checkpoints.new_tool(other, earlier)
            driver.close()
            with closing(fixture._driver()) as installed:
                installed.managed_oauth = installed.direct_mode = True
                installed.checkpoints = ReceiptCheckpoints(storage)
                new_identity = {**identity, "generation": key[2] + 1}
                handoff = {**new_identity, "receipt_generation": key[2], "continuation_only": True}
                for replay in (original, submitted, rewritten, reminder):
                    with self.assertRaisesRegex(InputRejection, "^outstanding_tool$"):
                        installed.prepare(handoff, encode(replay))
                with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                    installed.prepare(handoff, encode(separate_message))
                self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.INSTALL_INTERRUPTED_RECEIPT)
                with closing(installed.prepare(new_identity, encode(separate_message))) as branch:
                    self.assertEqual(branch.kind, "new")
                    self.assertEqual(branch.actor.identity[:5], (*key[:2], key[2] + 1, *key[3:5]))
                    self.assertEqual(branch.actor.cold_history.submitted_prompt(), "继续")
                    self.assertEqual(branch.actor.cold_history.history[-1]["content"], original["messages"][-1]["content"])
                self.assertEqual(installed.checkpoints.find(key, for_fork=True)[4], revision)
                self.assertEqual(installed.checkpoints.find(other, for_fork=True)[4], earlier)

    def test_install_handoff_keeps_compacted_receipts_available_after_cancel(self):
        """换代使用原修订导入压缩历史，取消和未投递失败后可接回。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with TemporaryDirectory() as directory, closing(fixture._driver(2)) as prior, closing(fixture._driver(2)) as driver:
            prior.checkpoints = ReceiptCheckpoints(directory)
            identity, old, original, compressed = self._compacted_receipts(prior)
            scope, revision = old.identity, old.receipt_revision
            target = (*scope[:2], scope[2] + 1, *scope[3:])
            prior.close()
            driver.checkpoints = ReceiptCheckpoints(directory)
            driver.managed_oauth = driver.direct_mode = True
            handoff = {**identity, "generation": target[2], "receipt_generation": scope[2], "continuation_only": True}

            changed = deepcopy(compressed)
            changed["messages"][1]["content"][0]["input"]["file_path"] = "other.png"
            with self.assertRaisesRegex(ValueError, "工具声明发生变化"):
                driver.prepare(handoff, encode(changed))
            self.assertEqual(driver.checkpoints.find(scope)[4], revision)
            self.assertIsNone(driver.checkpoints.find(target))

            with closing(driver.prepare(handoff, encode(compressed))) as cancelled:
                self.assertEqual(cancelled.kind, "recovered")
                self.assertEqual(cancelled.actor.identity, target)
                self.assertEqual(cancelled.actor.receipt_revision, revision)
                self.assertEqual(cancelled.direct_options["messages"], compressed["messages"])
            self.assertIsNone(driver.checkpoints.find(scope))
            self.assertIsNotNone(driver.checkpoints.find(scope[:5]))
            with closing(driver.prepare(handoff, encode(original))) as recovered:
                self.assertEqual(recovered.actor.receipt_revision, revision)

            with closing(driver.prepare(handoff, encode(compressed))) as interrupted:
                request = interrupted.request_digest
                with closing(interrupted.send({})):
                    self.assertFalse(driver.checkpoints.waiting_revision(target, revision))

            with closing(driver.prepare(handoff, encode(compressed))) as recovered:
                self.assertEqual((recovered.actor.receipt_revision, recovered.request_digest), (revision, request))
                self.assertEqual(recovered.answers, {
                    block["tool_use_id"]: block for block in compressed["messages"][2]["content"]
                })

    def test_install_handoff_requires_unique_compacted_receipt(self):
        """压缩后存在两个候选时拒绝转交，原历史仍可精确识别。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with TemporaryDirectory() as directory, closing(fixture._driver(2)) as prior, closing(fixture._driver(2)) as driver:
            prior.checkpoints = ReceiptCheckpoints(directory)
            identity, old, original, compressed = self._compacted_receipts(prior)
            scope, revision = old.identity, old.receipt_revision
            proof = prior.checkpoints.find(scope)
            prior.checkpoints.offer((*scope[:5], "other"), proof[0], "other-history", proof[2], 60, agent_scope=scope[:5])
            prior.close()
            driver.checkpoints = ReceiptCheckpoints(directory)
            driver.managed_oauth = driver.direct_mode = True
            handoff = {**identity, "generation": scope[2] + 1, "receipt_generation": scope[2], "continuation_only": True}
            with self.assertRaisesRegex(InputRejection, "unrecoverable_tool"):
                driver.prepare(handoff, encode(compressed))
            self.assertEqual(driver.checkpoints.find(scope)[4], revision)
            with closing(driver.prepare(handoff, encode(original))) as recovered:
                self.assertEqual(recovered.actor.receipt_revision, revision)

    def test_compacted_receipts_park_the_original_when_the_only_slot_is_full(self):
        """只有一个物理位时先保存原回执，独立准备失败后仍可接回。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with closing(fixture._driver(1, physical=1)) as driver, ThreadPoolExecutor(max_workers=1) as pool:
            identity, old, original, compressed = self._compacted_receipts(driver)
            prepared = pool.submit(driver.prepare, identity, encode(compressed))
            self.assertTrue(old.dead.wait(2))
            driver._retire(old)
            with closing(prepared.result(2)) as branch:
                self.assertEqual(branch.kind, "new")
                self.assertEqual(driver.capacity.snapshot().in_use, 1)
            continuation = {**identity, "continuation_only": True}
            with closing(driver.prepare(continuation, encode(original))) as recovered:
                self.assertEqual(recovered.kind, "recovered")
                self.assertEqual(recovered.actor.receipt_revision, old.receipt_revision)

    def test_history_fork_keeps_an_original_with_the_same_opening_or_a_live_claim(self):
        """原开头一致或回执已经认领时，新轮保留原进程。@return 无。"""
        fixture = test_tui_session.SessionTests()
        for same_opening in (False, True):
            with self.subTest(same_opening=same_opening), ExitStack() as stack:
                driver = stack.enter_context(closing(fixture._driver(2)))
                identity, old, original, compressed = self._compacted_receipts(driver)
                if same_opening:
                    compressed["messages"].insert(0, original["messages"][0])
                else:
                    continuation = {**identity, "continuation_only": True}
                    stack.enter_context(closing(driver.prepare(continuation, encode(original))))
                call = {"type": "tool_use", "id": "new_read", "name": "Read", "input": {}}
                fixture._offered(driver.prepare(identity, encode(compressed)), call)
                self.assertFalse(old.dead.is_set())

    def test_owned_receipt_keeps_actor_and_adjacent_content(self):
        """原组续轮保留文字、图片和原位缓存断点。@return 无。"""
        fixture = test_tui_session.SessionTests()
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                 "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="}}
        for native in (False, True):
            for text in ("[Image: original 2560x1271, displayed at 2000x993.]", "请结合结果继续分析。"):
                with self.subTest(native=native, text=text), closing(fixture._driver()) as driver:
                    driver.managed_oauth = driver.direct_mode = True
                    identity = {**fixture._identity("receipt-input"), "native_cold_history": True,
                                "receipt_fork_session_protocol": True}
                    body = {**fixture._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
                    if native:
                        identity["input_format"] = "claude_code"
                        body.update(system=[{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                                    metadata={"user_id": json.dumps({"session_id": "410ebf12-e3f7-4f2f-8641-6ecba5db26ee",
                                                                    "account_uuid": "", "device_id": "a" * 64})})
                    call = {"type": "tool_use", "id": "owned", "name": "Read", "input": {}}
                    actor = fixture._offered(driver.prepare(identity, encode(body)), call)
                    result = {"type": "tool_result", "tool_use_id": call["id"], "content": "已完成读取"}
                    blocks = [result, {"type": "text", "text": text,
                                       "cache_control": {"type": "ephemeral", "ttl": "1h"}}, image]
                    body["messages"].extend([{"role": "assistant", "content": [call]},
                                             {"role": "user", "content": blocks}])
                    with closing(driver.prepare({**identity, "continuation_only": True}, encode(body))) as handle:
                        self.assertIs(handle.actor, actor)
                        self.assertEqual(handle.kind, "continuation")
                        self.assertEqual(handle.answers, {call["id"]: result})
                        self.assertEqual(handle.direct_options["messages"][-1]["content"], blocks)
                        self.assertEqual(handle.direct_options["messages"][0], body["messages"][0])

    def test_new_declarations_keep_independent_history_available(self):
        """原组的根设置变化后，合法新声明交由既有完整历史分支承接。@return 无。"""
        fixture = test_tui_session.SessionTests()
        for cold, detail in ((False, ToolHistoryChangeDetail.RECEIPT_PLAN_MISMATCH),
                             (True, ToolHistoryChangeDetail.RECEIPT_BOUNDARY_MISMATCH)):
            with self.subTest(cold=cold), closing(fixture._driver(2)) as driver:
                driver.managed_oauth = driver.direct_mode = True
                identity = {**fixture._identity("new-declarations"), "native_cold_history": True,
                            "receipt_fork_session_protocol": True}
                body = {**fixture._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
                call = {"type": "tool_use", "id": "owned", "name": "Read", "input": {}}
                actor = fixture._offered(driver.prepare(identity, encode(body)), call)
                if cold:
                    with actor.changed:
                        self.assertTrue(actor._retire_waiting_receipt())
                    driver._retire(actor)
                follow = json.loads(fixture._returning(body, [call], call["id"]))
                follow["tools"].append({"name": "NewTool", "input_schema": {"type": "object"}})
                follow["messages"][-1]["content"].append({"type": "text", "text": "请使用新增工具继续。"})
                with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as independent:
                    driver.prepare({**identity, "continuation_only": True}, encode(follow))
                self.assertIs(independent.exception.detail, detail)
                with closing(driver.prepare(identity, encode(follow))) as handle:
                    self.assertIsNot(handle.actor, actor)
                    self.assertEqual(handle.kind, "new")
                    self.assertEqual(handle.direct_options["messages"][-1]["content"], follow["messages"][-1]["content"])

    def test_origin_process_history_change_reports_missing_or_incompatible_state(self):
        """同一真实准备入口区分进程缺失、旧进程无历史和原生模式差异。@return 无。"""
        fixture = test_tui_session.SessionTests()
        session = "410ebf12-e3f7-4f2f-8641-6ecba5db26ee"
        identity = {**fixture._identity(session), "input_format": "claude_code", "native_cold_history": True,
                    "receipt_fork_session_protocol": True}
        body = {**fixture._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
        call = {"type": "tool_use", "id": "owned", "name": "Read", "input": {}}
        follow = json.loads(fixture._returning(body, [call], call["id"]))
        follow["top_p"] = 0.5
        for detail in (ToolHistoryChangeDetail.ACTOR_MISSING, ToolHistoryChangeDetail.MISSING_COLD_HISTORY,
                       ToolHistoryChangeDetail.NATIVE_MODE_MISMATCH):
            with self.subTest(detail=detail), closing(fixture._driver()) as driver:
                driver.managed_oauth = driver.direct_mode = True
                if detail is ToolHistoryChangeDetail.MISSING_COLD_HISTORY:
                    actor = fixture._offered(driver.prepare(identity, encode(body)), call)
                    actor.cold_history = None
                elif detail is ToolHistoryChangeDetail.NATIVE_MODE_MISMATCH:
                    native = {**body, "system": [{"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK."}],
                              "metadata": {"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})}}
                    fixture._offered(driver.prepare(identity, encode(native)), call)
                continuation = {**identity, "continuation_only": True}
                with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
                    driver.prepare(continuation, encode(follow))
                self.assertIs(rejected.exception.detail, detail)
                if detail is ToolHistoryChangeDetail.ACTOR_MISSING:
                    with self.assertRaisesRegex(InputRejection, "^unrecoverable_tool$") as ordinary:
                        driver.prepare({**continuation, "receipt_fork_session_protocol": False}, encode(follow))
                    self.assertIsNone(ordinary.exception.detail)

    def test_large_callback_reassembles_independent_replies(self):
        """大历史和并行图像回执完整分段，原回调各自只领取一次。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with closing(fixture._driver()) as driver, closing(driver.prepare(fixture._identity("large"), encode(fixture._body()))) as handle:
            actor = handle.actor
            values = [{"modelOptions": {"messages": [{"role": "user", "content": "合成🪶\n\"" * 700000}]}},
                      {"results": [{"type": "tool_result", "tool_use_id": "large-image", "content": [
                          {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "a" * 4500000}}]}]}]
            replies = [actor.chunk_reply(value) for value in values]
            self.assertEqual(len(actor.outgoing_replies), 2)
            for expected, first in zip(values, replies):
                parts, offset = [first["part"]], first["next"]
                while offset is not None:
                    more = actor.callback("/reply", {"reply": first["reply"], "offset": offset})
                    parts.append(more["part"])
                    offset = more["next"]
                self.assertEqual(json.loads("".join(parts)), expected)
            self.assertEqual(actor.outgoing_replies, {})
            self.assertEqual(actor.chunk_reply({"pending": "原轮"}), {"pending": "原轮"})

    def test_busy_original_and_new_branch_each_receive_their_tools(self):
        """原轮在途时，独立历史和它后续的工具回执使用同一子轮。@return 无。"""
        fixture = test_tui_session.SessionTests()
        with closing(fixture._driver(3)) as driver:
            driver.managed_oauth = driver.direct_mode = True
            identity = {**fixture._identity("busy-question"), "native_cold_history": True,
                        "receipt_fork_session_protocol": True}
            body = {**fixture._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
            call = {"type": "tool_use", "id": "owned", "name": "Read", "input": {}}
            fixture._offered(driver.prepare(identity, encode(body)), call)
            body["messages"].extend([{"role": "assistant", "content": [call]}, {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call["id"], "content": "原结果"}]}])
            continuation = {**identity, "continuation_only": True}
            integer = deepcopy(body)
            integer["messages"][-2]["content"][0]["input"] = {"count": 10}
            equivalent = deepcopy(integer)
            equivalent["messages"][-2]["content"][0]["input"] = {
                "count": 10.0, "caller": {"type": "direct"}, "cache_control": {"type": "ephemeral"}}
            self.assertEqual(_receipt_request(integer, continuation), _receipt_request(equivalent, continuation))
            equivalent["messages"][-2]["content"][0]["input"]["count"] = True
            self.assertNotEqual(_receipt_request(integer, continuation), _receipt_request(equivalent, continuation))
            with closing(driver.prepare(continuation, encode(body))) as handle:
                events = handle.send({})
                handle.actor.finished = False
                changed = {**body, "messages": [*body["messages"][:-1], {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "owned", "content": "独立历史的结果"}]}]}
                with self.assertRaises(InputRejection) as independent:
                    driver.prepare(continuation, encode(changed))
                self.assertEqual(independent.exception.code, "tool_history_changed")
                self.assertIs(independent.exception.detail, ToolHistoryChangeDetail.DISTINCT_RECEIPT)
                next_tool = {**call, "id": "next_read"}
                branch = fixture._offered(driver.prepare(identity, encode(changed)), next_tool)
                self.assertNotEqual(branch.identity, handle.actor.identity)
                self.assertIs(handle.actor.claim, handle)
                next_result = {"type": "tool_result", "tool_use_id": "next_read", "content": "子轮结果"}
                follow = {**changed, "messages": [*changed["messages"],
                          {"role": "assistant", "content": [next_tool]},
                          {"role": "user", "content": [next_result]}]}
                with closing(driver.prepare(continuation, encode(follow))) as child:
                    self.assertIs(child.actor, branch)
                    self.assertEqual(child.answers, {"next_read": next_result})
                    boundary = branch.cold_history.receipt_boundary()
                    self.assertEqual(ColdHistory.from_receipt_boundary(follow, boundary,
                                                                       direct_options=child.direct_options),
                                     branch.cold_history)
                events.close()

    def test_native_json_fallback_keeps_original_receipt_digest(self):
        """独立历史兜底继续复用原生 SSE 降额回退的原摘要。@return 无。"""
        identity = {"input_format": "claude_code"}
        body = {"model": "claude-sonnet-4-6", "max_tokens": 128000, "stream": True,
                "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                "metadata": {"user_id": json.dumps({"session_id": "410ebf12-e3f7-4f2f-8641-6ecba5db26ee",
                                                       "account_uuid": "", "device_id": "a" * 64})},
                "messages": [{"role": "user", "content": "完整回执与附带文字"}]}
        original = _receipt_request(body, identity)
        fallback = {**body, "stream": False, "max_tokens": 64000}
        self.assertEqual(_receipt_retry(fallback, identity, original, 128000, history_fallback=True), original)
        changed = {**fallback, "temperature": 0.4}
        with self.assertRaisesRegex(InputRejection, "^tool_history_changed$") as rejected:
            _receipt_retry(changed, identity, original, 128000, history_fallback=True)
        self.assertIs(rejected.exception.detail, ToolHistoryChangeDetail.RECEIPT_MISMATCH)

    def test_first_failure_keeps_submission_stage(self):
        """许可前与许可后保持实际提交事实，诊断仅保存首错类别。@return 无。"""
        fixture = test_tui_session.SessionTests()
        for claimed in (False, True):
            with self.subTest(claimed=claimed), closing(fixture._driver()) as driver:
                with closing(driver.prepare(fixture._identity("failure"), encode(fixture._body()))) as handle:
                    actor = handle.actor
                    actor.step = WireStep([])
                    actor.step.claimed = claimed
                    log = StringIO()
                    with redirect_stderr(log):
                        actor.abort(ValueError("业务内容不进入诊断"), stage="/begin")
                        failure = actor.failure
                        actor.abort(OSError("后续清理异常"), stage="process")
                    self.assertIsInstance(failure, ModelResponseError)
                    self.assertIs(actor.failure, failure)
                    self.assertEqual(failure.before_send, not claimed)
                    self.assertEqual(failure.status, 502 if claimed else 503)
                    entry = json.loads(log.getvalue())
                    self.assertEqual(entry["exception_type"], "ValueError")
                    self.assertEqual(entry["stage"], "/begin")
                    self.assertNotIn("业务内容", log.getvalue())

    def test_rewritten_branch_receipt_routes_around_stale_root_recovered_checkpoint(self):
        """根会话残留旧 recovered 记录时，分支断流后的冷恢复与降级改写不误报 422/409 且同组防重不退化。@return 无。"""
        fixture = test_tui_session.SessionTests()
        session = "8c0fc293-6a10-4649-b698-938efe90d44f"
        identity = {**fixture._identity(session), "input_format": "claude_code", "receipt_fork_session_protocol": True}
        continuation = {**identity, "continuation_only": True}
        base = {
            **fixture._body(),
            "system": [
                {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.354.5be; cc_entrypoint=cli;"},
                {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            ],
            "metadata": {"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})},
            "tools": [
                {"name": "ToolSearch", "input_schema": {"type": "object"}},
                {"name": "Bash", "input_schema": {"type": "object"}},
            ],
        }
        old_call = {"type": "tool_use", "id": "toolu_old_root", "name": "Bash", "input": {"command": "pwd"}}
        branch_call = {"type": "tool_use", "id": "toolu_branch_bash", "name": "Bash", "input": {"command": "npm test"}}
        refs = [
            {"type": "tool_reference", "tool_name": "mcp__plugin_playwright_playwright__browser_navigate"},
            {"type": "tool_reference", "tool_name": "Monitor"},
        ]
        branch_input = {
            **base,
            "messages": [
                {"role": "user", "content": "检查页面并跑测试"},
                {"role": "system", "content": "Today's date is 2026-12-26."},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_search", "name": "ToolSearch", "input": {"query": "playwright"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_search", "content": refs},
                ]},
                {"role": "assistant", "content": "准备执行测试"},
                {"role": "user", "content": "开始"},
            ],
        }
        branch_return = {
            **branch_input,
            "messages": [
                *branch_input["messages"],
                {"role": "assistant", "content": [branch_call]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": branch_call["id"], "content": "命令已转入后台"},
                ]},
                {"role": "system", "content": [
                    {"type": "text", "text": "One of your commands was slow.", "cache_control": {"type": "ephemeral"}},
                ]},
            ],
        }
        downgraded_return = {
            **branch_return,
            "messages": [
                {"role": "user", "content": "检查页面并跑测试"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_search", "name": "ToolSearch", "input": {"query": "playwright"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_search", "content": [{"type": "text", "text": "已加载"}]},
                ]},
                {"role": "assistant", "content": "准备执行测试"},
                {"role": "user", "content": "开始"},
                {"role": "assistant", "content": [branch_call]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": branch_call["id"], "content": "命令已转入后台"},
                ]},
            ],
        }
        with TemporaryDirectory() as storage, closing(fixture._driver(3)) as driver:
            driver.managed_oauth = driver.direct_mode = True
            driver.checkpoints = ReceiptCheckpoints(storage)

            # 1. 根会话完成过一次恢复，在 receipts 表保留未过期的 state='recovered' 旧记录。
            root_actor = fixture._offered(driver.prepare(identity, encode(base)), old_call)
            root_key, root_rev = root_actor.identity, root_actor.receipt_revision
            root_return = json.loads(fixture._returning(base, [old_call], old_call["id"]))
            root_req = _receipt_request(root_return, continuation)
            self.assertTrue(driver.checkpoints.submit(root_key, root_rev, root_req, True, attempt_id="root-rec"))
            self.assertTrue(driver.checkpoints.finish_recovery(root_key, root_rev, "root-rec", root_req, completed=True))
            root_actor.abort()
            driver._retire(root_actor)

            # 2. 独立分支签发 branch_call，首试已提交写入非空 request 后中途断流退场（保持 state='open'）。
            branch_actor = fixture._offered(driver.prepare(identity, encode(branch_input)), branch_call)
            branch_key, branch_rev = branch_actor.identity, branch_actor.receipt_revision
            self.assertNotEqual(branch_key, root_key)
            branch_req = _receipt_request(branch_return, continuation)
            self.assertTrue(driver.checkpoints.submit(branch_key, branch_rev, branch_req, False))
            branch_actor.abort()
            driver._retire(branch_actor)

            # 3. 带 tool_reference + 尾部 system 行的原样重试：冷恢复直接成功，且出站原样保留 tool_reference。
            with closing(driver.prepare(continuation, encode(branch_return))) as recovered:
                self.assertEqual(recovered.kind, "recovered")
                self.assertEqual(recovered.direct_options["messages"][3]["content"][0]["content"], refs)

            # 4. 客户端降级剥离 system 行改变前缀：必须路由回 branch_key 报 RECEIPT_MISMATCH，绝不误撞根会话 409。
            with self.assertRaises(InputRejection) as mismatch:
                driver.prepare(continuation, encode(downgraded_return))
            self.assertEqual(mismatch.exception.code, "tool_history_changed")
            self.assertIs(mismatch.exception.detail, ToolHistoryChangeDetail.RECEIPT_MISMATCH)
            with closing(driver.prepare(identity, encode(downgraded_return))) as forked:
                self.assertEqual(forked.kind, "new")
                self.assertEqual(forked.direct_options["messages"], downgraded_return["messages"])

            # 5. 安全边界 A：同一旧根工具组重放仍严格返回 409 recovery_used。
            with self.assertRaisesRegex(InputRejection, "^recovery_used$"):
                driver.prepare(continuation, encode(root_return))

            # 6. 安全边界 B：若当前分支本身已进入 tool_started 或 recovered，剥离 system 行改前缀仍严格拦 409。
            driver.checkpoints.new_tool(branch_key, branch_rev)
            with self.assertRaisesRegex(InputRejection, "^outstanding_tool$"):
                driver.prepare(continuation, encode(downgraded_return))

            # 7. 无 agent_tool_history 命中时，提交与根会话完全无交集的新工具 ID 不误报根会话 409，走 ACTOR_MISSING。
            unindexed_call = {"type": "tool_use", "id": "toolu_disjoint_new", "name": "Bash", "input": {"command": "id"}}
            disjoint = json.loads(fixture._returning(base, [unindexed_call], unindexed_call["id"]))
            with self.assertRaises(InputRejection) as missing:
                driver.prepare(continuation, encode(disjoint))
            self.assertEqual(missing.exception.code, "tool_history_changed")
            self.assertIs(missing.exception.detail, ToolHistoryChangeDetail.ACTOR_MISSING)

            # 8. 安全边界 C：多工具检查点仅交部分重叠 tool_use_id 仍须严格保留 409，禁止部分回执绕过防重。
            multi_session = "22222222-3333-4444-5555-666666666666"
            multi_id = {**fixture._identity(multi_session), "input_format": "claude_code", "receipt_fork_session_protocol": True}
            multi_cont = {**multi_id, "continuation_only": True}
            multi_body = {
                **base,
                "metadata": {"user_id": json.dumps({"session_id": multi_session, "account_uuid": "", "device_id": "a" * 64})},
            }
            pair_a = {"type": "tool_use", "id": "toolu_pair_a", "name": "Bash", "input": {"command": "echo a"}}
            pair_b = {"type": "tool_use", "id": "toolu_pair_b", "name": "Bash", "input": {"command": "echo b"}}
            multi_key = tuple(multi_id[k] for k in ("account_id", "environment_id", "generation", "principal_id", "session_id"))
            multi_rev = driver.checkpoints.offer(
                multi_key, "multi-native", history_digest(multi_body["messages"]),
                [receipt_snapshot(pair_a), receipt_snapshot(pair_b)], 3600, agent_scope=multi_key,
            )
            self.assertTrue(driver.checkpoints.submit(multi_key, multi_rev, "multi-req", True, attempt_id="multi-rec"))
            self.assertTrue(driver.checkpoints.finish_recovery(multi_key, multi_rev, "multi-rec", "multi-req", completed=True))
            partial_overlap = json.loads(fixture._returning(multi_body, [pair_a], pair_a["id"]))
            with self.assertRaisesRegex(InputRejection, "^recovery_used$"):
                driver.prepare(multi_cont, encode(partial_overlap))

    def test_ordinary_api_rewritten_prefix_preserves_branch_anti_duplication(self):
        """普通 API 前缀改写时仍定位到原分支，不因根会话旧 recovered 检查点绕过原分支在途认领与 409 防重。@return 无。"""
        fixture = test_tui_session.SessionTests()
        session = "ordinary-rewritten-branch"
        identity = {**fixture._identity(session), "native_cold_history": True, "receipt_fork_session_protocol": True}
        continuation = {**identity, "continuation_only": True}
        tool = {"name": "Bash", "input_schema": {"type": "object"}}
        root_body = {**fixture._body(), "tools": [tool]}
        root_call = {"type": "tool_use", "id": "toolu_ord_root", "name": "Bash", "input": {"command": "pwd"}}
        branch_call = {"type": "tool_use", "id": "toolu_ord_branch", "name": "Bash", "input": {"command": "ls"}}
        branch_input = {
            **root_body,
            "messages": [
                {"role": "user", "content": "分支首问"},
                {"role": "assistant", "content": "收到"},
                {"role": "user", "content": "执行检查"},
            ],
        }
        branch_return = {
            **branch_input,
            "messages": [
                *branch_input["messages"],
                {"role": "assistant", "content": [branch_call]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": branch_call["id"], "content": "ok"}]},
            ],
        }
        rewritten_return = {
            **root_body,
            "messages": [
                {"role": "user", "content": "压缩后的摘要历史"},
                {"role": "assistant", "content": [branch_call]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": branch_call["id"], "content": "ok"}]},
            ],
        }
        with TemporaryDirectory() as storage, closing(fixture._driver(3)) as driver:
            driver.managed_oauth = driver.direct_mode = True
            driver.checkpoints = ReceiptCheckpoints(storage)

            # 1. 根会话残留旧 recovered 记录。
            root_actor = fixture._offered(driver.prepare(identity, encode(root_body)), root_call)
            root_key, root_rev = root_actor.identity, root_actor.receipt_revision
            root_ret = json.loads(fixture._returning(root_body, [root_call], root_call["id"]))
            root_req = _receipt_request(root_ret, continuation)
            self.assertTrue(driver.checkpoints.submit(root_key, root_rev, root_req, True, attempt_id="ord-root"))
            self.assertTrue(driver.checkpoints.finish_recovery(root_key, root_rev, "ord-root", root_req, completed=True))
            root_actor.abort()
            driver._retire(root_actor)

            # 2. 独立分支签发 branch_call，且处于 prepare->send 未发送真并发窗口。
            branch_actor = fixture._offered(driver.prepare(identity, encode(branch_input)), branch_call)
            branch_key, branch_rev = branch_actor.identity, branch_actor.receipt_revision
            self.assertNotEqual(branch_key, root_key)
            with closing(driver.prepare(continuation, encode(branch_return))) as live_claim:
                self.assertIs(live_claim.actor, branch_actor)
                branch_actor.finished = False
                with self.assertRaises(InputRejection) as racing:
                    driver.prepare(continuation, encode(rewritten_return))
                self.assertEqual(racing.exception.code, "tool_history_changed")
                # 必须返回 ACTOR_DEAD_OR_CLAIMED（网关不放行 source_distinct），绝不能落回根会话报 ACTOR_MISSING。
                self.assertIs(racing.exception.detail, ToolHistoryChangeDetail.ACTOR_DEAD_OR_CLAIMED)

            # 3. 分支退场且已进入 tool_started：前缀改写仍严格返回 409 outstanding_tool。
            branch_req = _receipt_request(branch_return, continuation)
            self.assertTrue(driver.checkpoints.submit(branch_key, branch_rev, branch_req, False))
            driver.checkpoints.new_tool(branch_key, branch_rev)
            branch_actor.abort()
            driver._retire(branch_actor)
            with self.assertRaisesRegex(InputRejection, "^outstanding_tool$"):
                driver.prepare(continuation, encode(rewritten_return))

            # 4. 分支已完成恢复：前缀改写仍严格返回 409 recovery_used。
            branch_call_2 = {"type": "tool_use", "id": "toolu_ord_branch_2", "name": "Bash", "input": {"command": "date"}}
            branch_actor_2 = fixture._offered(driver.prepare(identity, encode(branch_input)), branch_call_2)
            branch_key_2, branch_rev_2 = branch_actor_2.identity, branch_actor_2.receipt_revision
            branch_return_2 = {
                **branch_input,
                "messages": [
                    *branch_input["messages"],
                    {"role": "assistant", "content": [branch_call_2]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": branch_call_2["id"], "content": "ok"}]},
                ],
            }
            rewritten_return_2 = {
                **root_body,
                "messages": [
                    {"role": "user", "content": "压缩后的摘要历史2"},
                    {"role": "assistant", "content": [branch_call_2]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": branch_call_2["id"], "content": "ok"}]},
                ],
            }
            req_2 = _receipt_request(branch_return_2, continuation)
            self.assertTrue(driver.checkpoints.submit(branch_key_2, branch_rev_2, req_2, True, attempt_id="ord-b2"))
            self.assertTrue(driver.checkpoints.finish_recovery(branch_key_2, branch_rev_2, "ord-b2", req_2, completed=True))
            branch_actor_2.abort()
            driver._retire(branch_actor_2)
            with self.assertRaisesRegex(InputRejection, "^recovery_used$"):
                driver.prepare(continuation, encode(rewritten_return_2))

    def test_direct_callback_value_error_logs_specific_stage_and_sanitized_reason(self):
        """直发流回调抛出 ValueError 时记录精确路径 stage 与脱敏固定 reason，且不泄露动态文案。@return 无。"""
        fixture = test_tui_session.SessionTests()
        cases = (
            ("/direct-chunk", ValueError("原版模型返回了未声明的客户端工具"), "undeclared_direct_tool"),
            ("/direct-signed", ValueError("思考增量与原版签名块不一致"), "thinking_signature_mismatch"),
            ("/repair-history", ValueError("包含敏感业务原文不应落日志"), None),
        )
        for path, exc, expected_reason in cases:
            with self.subTest(path=path, reason=expected_reason), closing(fixture._driver()) as driver:
                driver.managed_oauth = driver.direct_mode = True
                cb_id = {**fixture._identity("cb-" + path.strip("/")), "native_cold_history": True}
                with closing(driver.prepare(cb_id, encode(fixture._body()))) as handle:
                    actor = handle.actor
                    actor.step = WireStep([])
                    actor.step.claimed = True
                    actor.callback = lambda *_args, _exc=exc: (_ for _ in ()).throw(_exc)
                    handler = _Callback.__new__(_Callback)
                    handler.path = path
                    payload = b"{}"
                    handler.headers = {"Authorization": "Bearer " + actor.bearer, "Content-Length": str(len(payload))}
                    handler.rfile = BytesIO(payload)
                    handler.wfile = BytesIO()
                    handler.server = SimpleNamespace(actor=actor)
                    handler.close_connection = False
                    handler.send_error = lambda *_a, **_kw: None
                    log = StringIO()
                    with redirect_stderr(log):
                        handler.do_POST()
                    entry = json.loads(log.getvalue())
                    self.assertEqual(entry["stage"], path)
                    self.assertEqual(entry["exception_type"], "ValueError")
                    self.assertEqual(entry.get("reason"), expected_reason)
                    self.assertNotIn("敏感业务原文", log.getvalue())
        self.assertEqual(_callback_failure_reason(RuntimeError("原版模型返回了未声明的客户端工具")), None)

