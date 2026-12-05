"""验证原组续轮、大回调交付和失败阶段的通用恢复。"""

from contextlib import closing, redirect_stderr
from io import StringIO
import json
import unittest

import test_tui_session
from tui_cold_history import ColdHistory
from tui_messages import ModelResponseError, WireStep, encode
from tui_input_policy import InputRejection
from tui_session import _receipt_request, _receipt_retry


class ContinuationTests(unittest.TestCase):
    """复用原会话夹具核对输入与实际提交归属。"""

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
        with closing(fixture._driver(2)) as driver:
            driver.managed_oauth = driver.direct_mode = True
            identity = {**fixture._identity("new-declarations"), "native_cold_history": True,
                        "receipt_fork_session_protocol": True}
            body = {**fixture._body(), "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
            call = {"type": "tool_use", "id": "owned", "name": "Read", "input": {}}
            actor = fixture._offered(driver.prepare(identity, encode(body)), call)
            follow = {**body, "tools": [*body["tools"], {"name": "NewTool", "input_schema": {"type": "object"}}],
                      "messages": [*body["messages"], {"role": "assistant", "content": [call]},
                                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "owned",
                                                                  "content": "合成结果"},
                                                                 {"type": "text", "text": "请使用新增工具继续。"}]}]}
            with self.assertRaises(InputRejection) as independent:
                driver.prepare({**identity, "continuation_only": True}, encode(follow))
            self.assertEqual(independent.exception.code, "tool_history_changed")
            with closing(driver.prepare(identity, encode(follow))) as handle:
                self.assertIsNot(handle.actor, actor)
                self.assertEqual(handle.kind, "new")
                self.assertEqual(handle.direct_options["messages"][-1]["content"], follow["messages"][-1]["content"])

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
            with closing(driver.prepare(continuation, encode(body))) as handle:
                events = handle.send({})
                handle.actor.finished = False
                changed = {**body, "messages": [*body["messages"][:-1], {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "owned", "content": "独立历史的结果"}]}]}
                with self.assertRaises(InputRejection) as independent:
                    driver.prepare(continuation, encode(changed))
                self.assertEqual(independent.exception.code, "tool_history_changed")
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
