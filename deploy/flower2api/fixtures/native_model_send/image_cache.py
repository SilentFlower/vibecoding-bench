"""用公开 Messages 与隔离模型收件核对图片缓存断点和工具归属。"""

from copy import deepcopy
from datetime import datetime
import json
from uuid import uuid4
from sys import stderr
from time import monotonic
from urllib.parse import urlencode

from verify_tui_final_tls import call, wait_for


FOLLOWUP_QUESTION = '这些图片进入历史后继续调用工具'


def _images(rows):
    result = []
    for row in rows:
        if not isinstance(row["content"], list):
            continue
        for block in row["content"]:
            if block["type"] == "image":
                result.append((row["role"], None, block))
            elif block["type"] == "tool_result" and isinstance(block.get("content"), list):
                result.extend((row["role"], block["tool_use_id"], nested)
                              for nested in block["content"] if nested["type"] == "image")
    return result


def verify_image_cache(manage, token, received, *, account, model, tool, image):
    """通过实际网关、CLI 与本地模型核对当前图片、历史及追加图文。

    @param manage 合成账号的管理入口。@param token 合成调用令牌。
    @param received 本地模型的实际收件。@param account 合成账号ID。@param model 测试模型。
    @param tool 由模型实际发起的工具声明。@param image 合成 PNG 图片块。
    @return 各来源与标记对应的状态、尝试次数和模型投递数。
    """
    manage("PUT", "settings", {"message_cache_control_rewrite": "off", "cache_control_ttl_rewrite": "off"})
    manage("PUT", f"accounts/{account}", {"tui_cli_version": "2.1.293"})
    report = []
    for native in (False, True):
        for ttl in (None, "default", "5m", "1h"):
            session = str(uuid4())
            picture = deepcopy(image)
            if ttl is not None:
                picture["cache_control"] = {"type": "ephemeral", **({"ttl": ttl} if ttl != "default" else {})}
            headers = {"x-session-id": session, "User-Agent": "flower2api-image-cache-fixture/1"}
            body = {"model": model, "max_tokens": 128, "tools": [tool], "stream": False,
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "先看这张合成图"}, picture]}]}
            if native:
                headers.update({"User-Agent": "claude-cli/2.1.293 (external, cli)", "x-app": "cli",
                                "x-claude-code-session-id": session})
                body.update(system=[{'type': 'text', 'text': 'x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli;'},
                                    {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                            metadata={"user_id": json.dumps({"session_id": session, "account_uuid": "", "device_id": "a" * 64})})

            def submit(request, phase, *, expected=200, posts=None):
                before = len(received)
                identifiers = []
                started = monotonic()
                status, raw = call(18090, "POST", "/v1/messages", token, request, headers,
                    observe_headers=lambda response: identifiers.append(response.getheader("x-cc2api-request-id")))
                client_seconds = monotonic() - started
                print(json.dumps({"event": "image-cache-case", "native": native, "ttl": ttl,
                                  "phase": phase, "status": status, "model_posts": len(received) - before}),
                      file=stderr, flush=True)
                assert status == expected, (native, ttl, phase, status, raw[:400])
                count = int(expected == 200) if posts is None else posts
                assert len(received) - before == count, (native, ttl, phase, len(received) - before)
                if count:
                    wire = received[-1][1]
                    assert _images(wire["messages"]) == _images(request["messages"]), (native, ttl, phase, "图片或归属变化")

                def finished():
                    rows = manage("GET", "request-diagnostics?" + urlencode({'correlation_id': identifiers[0]}))['items']
                    if any(row['request_id'] == identifiers[0] and row.get('finished_at') for row in rows):
                        return manage("GET", "request-diagnostics/" + identifiers[0])

                detail = wait_for(finished)
                assert detail["request"]["attempt_count"] == count, (native, ttl, phase, detail["request"]["attempt_count"])
                request_started = datetime.fromisoformat(detail['request']['started_at'])
                request_seconds = (datetime.fromisoformat(detail['request']['finished_at']) - request_started).total_seconds()
                prepare_seconds = ((datetime.fromisoformat(detail['attempts'][0]['started_at']) - request_started).total_seconds()
                                   if detail['attempts'] else None)
                report.append({"input": "claude_code" if native else "messages", "ttl": ttl, "phase": phase,
                               "http_status": status, "model_posts": count, "attempts": len(detail["attempts"]),
                               'prepare_seconds': prepare_seconds, 'request_seconds': request_seconds,
                               'client_seconds': round(client_seconds, 6)})
                return json.loads(raw)

            first = submit(body, "current")
            issued, = [block for block in first["content"] if block["type"] == "tool_use"]
            result = {"type": "tool_result", "tool_use_id": issued["id"],
                      "content": [{"type": "text", "text": "工具原结果"}, picture]}
            added = {"type": "text", "text": "工具执行期间新增的问题和图片"}
            # 普通入口复用工具结果加末尾新指令的分支；完整 CC 另保留独立用户图片。
            tail = [result, added, picture] if native else [result, added]
            follow = {**body, "messages": [*body["messages"], {"role": "assistant", "content": first["content"]},
                                           {"role": "user", "content": tail}]}
            foreign = deepcopy(follow)
            foreign["messages"][-1]["content"][0]["tool_use_id"] = "toolu_foreign_image"
            submit(foreign, "foreign_tool", expected=400)
            second = submit(follow, "tool_and_added_image")
            wire = received[-1][1]
            results = [block for row in wire["messages"] if isinstance(row["content"], list)
                       for block in row["content"] if block.get("tool_use_id") == issued["id"]]
            assert len(results) == 1 and results[0]["content"] == result["content"], (native, ttl, "工具结果变化")
            assert sum(block.get("text", "").rstrip("\n") == added["text"]
                       for row in wire["messages"] if row["role"] == "user" and isinstance(row["content"], list)
                       for block in row["content"]) == 1, (native, ttl, "新增问题归属变化")
            later = {**body, "messages": [*follow["messages"], {"role": "assistant", "content": second["content"]},
                     {"role": "user", "content": FOLLOWUP_QUESTION}]}
            third = submit(later, "history_new_tool")
            newer, = [block for block in third["content"] if block["type"] == "tool_use"]
            assert newer['id'] != issued['id']
            # 新问题已经发送并登记新工具后，旧组仍能按原历史独立交回一次。
            original = {**body, "messages": [*body["messages"], {"role": "assistant", "content": first["content"]},
                        {"role": "user", "content": [result]}]}
            original_reply = submit(original, "late_original_receipt")
            replayed_reply = submit(original, "duplicate_original_receipt", posts=0)
            assert replayed_reply == original_reply, (native, ttl, '重复回执的已交付响应变化')
            newer_result = {"type": "tool_result", "tool_use_id": newer['id'], 'content': '新问题的工具结果'}
            final = {**later, "messages": [*later["messages"], {"role": "assistant", "content": third["content"]},
                     {"role": "user", "content": [newer_result]}]}
            submit(final, "new_question_receipt")
            if native and ttl is None:
                for phase, history, pictures in (
                    ("history_image_next_paste", [{"type": "text", "text": "此前的图片 [Image #1]"}, picture], 1),
                    ("history_text_next_paste", [{"type": "text", "text": "此前的图片 [Image #1]"}], 1),
                    ("history_text_two_pastes_at_ten", [{"type": "text", "text": "此前的图片 [Image #9]"}], 2),
                    ("two_current_pastes", None, 2),
                ):
                    session = str(uuid4())
                    headers = {**headers, "x-session-id": session, "x-claude-code-session-id": session}
                    request = {**body, "metadata": {"user_id": json.dumps({
                        "session_id": session, "account_uuid": "", "device_id": "a" * 64})}}
                    # 压缩历史可以只保留文字编号。实际 CLI 仍从其原编号继续，本次附件逐张确认。
                    prior = ([{"role": "user", "content": history},
                              {"role": "assistant", "content": "已看过此前图片。"}] if history else [])
                    request["messages"] = [*prior, {"role": "user", "content": [
                        {"type": "text", "text": "继续看本次图片"}, *[deepcopy(picture) for _ in range(pictures)]]}]
                    answer = submit(request, phase)
                    issued, = [block for block in answer["content"] if block["type"] == "tool_use"]
                    # 每个独立图片场景都消费自己的工具组，避免未决父轮占满后续场景的真实额度。
                    receipt = {**request, "messages": [*request["messages"],
                        {"role": "assistant", "content": answer["content"]}, {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": issued["id"], "content": "本次图片工具完成"}]}]}
                    submit(receipt, phase + "_receipt")
    return {"image_cache": report, "model_posts": len(received), "real_model_requests": 0}
