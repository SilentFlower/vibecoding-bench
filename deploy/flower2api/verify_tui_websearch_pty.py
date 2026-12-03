"""用两端原版 Claude Code 的交互 PTY 验证公开 V2 WebSearch。"""

from argparse import ArgumentParser
from functools import partial
from hashlib import file_digest
import json
from os import write
from pathlib import Path
from shutil import which
from socket import if_nameindex
from subprocess import Popen, check_output
from sys import executable, path as module_path
from tempfile import TemporaryDirectory
from threading import Event, local
from unittest.mock import patch
from uuid import uuid4

import verify_tui_cold_history as fixture
import verify_tui_concurrency as pty
from verify_tui_concurrency import Terminal, frame, wait_for
from verify_tui_egress_owner import CLI_SHA256
from verify_tui_installed_direct_stock import install_stock_policy, observe_stock_proxy
from tui_message_json import MessageJSON


MODEL = "claude-opus-5-5"
CLI = Path("/cli/2.1.293/node_modules/.bin/claude")
ORIGIN = "http://127.0.0.1:18090"
QUERY = "Flower2API isolated WebSearch source"
PROMPT = "FLOWER_WEBSEARCH_PTY"
CONTINUED = "FLOWER_WEBSEARCH_RECEIPT_DELIVERED"
OUTER_TOOL_ID = "toolu_flower_websearch_pty"
SOURCE_ID = "srvtoolu_flower_websearch_pty"
URL = "https://search.example.org/flower"
TITLE = "Flower2API PTY source"
READ_PROMPT = "FLOWER_READ_AFTER_SEARCH"
READ_ID = "toolu_flower_read_after_search"
NOTE = "原终端中的合成便签"
READ_DONE = "FLOWER_READ_RECEIPT_CONFIRMED"
NO_SEARCH_SUMMARY = "Verified no-search summary."
SEARCH_SUMMARY = "Verified search summary."
SUFFIX = "https://example.org.evil.test/flower"
PATH_URL = "https://example.org/blog/pty-proof"
PATH_OTHER = "https://example.org/blogger/pty-proof"
PATH_DOT = "https://example.org/blog/%2e%2e/outside/pty-proof"
ERROR_TEXT = "Web search error: unavailable"
NO_REQUEST_ID = "unavailable-no-request-id"
UNAVAILABLE_CASES = ("unavailable", NO_REQUEST_ID)
ZERO_CASES = ("zero", "zero-json")
DOMAIN_FILTERS = {
    **dict.fromkeys(("allow", "empty", *UNAVAILABLE_CASES, *ZERO_CASES, "missing-receipt", "incomplete-receipt"),
                    ("allowed_domains", "example.org")),
    "block": ("blocked_domains", "example.org"),
    "allow-path": ("allowed_domains", "example.org/blog"),
    "block-path": ("blocked_domains", "example.org/blog/*"),
}
CASES = ("sse", "json", *ZERO_CASES, "allow", "block", "allow-path", "block-path", "max", "invalid-domains", "invalid-max", "disabled",
         "overflow", *UNAVAILABLE_CASES, "empty", "foreign", "revoked", "provider-http-error", "missing-receipt",
         "incomplete-receipt", "cancel")
INPUT_REJECTIONS = ("invalid-domains", "invalid-max", "disabled")


class ModelEndpoint(fixture.QuietHandler):
    """接受固定版原版 CLI 使用的 Messages beta 查询。"""

    response_kind = local()

    def parse_request(self):
        """归一夹具内部的路径。@return HTTP 请求是否合法。"""
        parsed = super().parse_request()
        if parsed and self.path == "/v1/messages?beta=true":
            self.path = "/v1/messages"
        return parsed

    def send_response(self, code, message=None):
        """为上游响应赋予可核对的合成回执号。@param code HTTP 状态。@param message 描述。@return 无。"""
        self.provider_error = getattr(self.response_kind, "error", False)
        self.response_kind.error = False
        super().send_response(503 if self.provider_error else code, message)
        if not getattr(self.response_kind, "omit_request_id", False):
            self.send_header("request-id", "req_" + uuid4().hex)
        self.response_kind.omit_request_id = False

    def send_header(self, name, value):
        """保留模型夹具的错误正文类型。@param name 响应头名称。@param value 响应头值。@return 无。"""
        if self.provider_error and name.lower() == "content-type":
            value = "application/json"
        super().send_header(name, value)


def messages_response(model, blocks, stop, *, search_count=None):
    """编码隔离上游的固定 Messages 事件。@param model 原生请求模型。
    @param blocks 响应块。@param stop 停止原因。@param search_count 实际搜索次数。@return SSE 字节。
    """
    usage = {"input_tokens": 11, "output_tokens": 7}
    if search_count is not None:
        usage["server_tool_use"] = {"web_search_requests": search_count}
    events = [{"type": "message_start", "message": {
        "type": "message", "id": "msg_" + uuid4().hex, "role": "assistant",
        "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 0},
    }}]
    for index, block in enumerate(blocks):
        start, delta = dict(block), None
        if "input" in start:
            start["input"] = {}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        elif block["type"] == "text":
            start["text"] = ""
            delta = {"type": "text_delta", "text": block["text"]}
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        if delta is not None:
            events.append({"type": "content_block_delta", "index": index, "delta": delta})
        events.append({"type": "content_block_stop", "index": index})
    events.extend([{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": usage}, {"type": "message_stop"}])
    return b"".join(map(frame, events))


def current_user_blocks(messages):
    """取得当前提交的用户内容。@param messages 模型收到的历史。@return 同一轮内容块。"""
    blocks = []
    for row in reversed(messages):
        if row["role"] == "assistant":
            break
        if row["role"] == "user":
            content = row["content"]
            blocks.extend(content if isinstance(content, list) else [{"type": "text", "text": content}])
    return blocks


def observe_search_process():
    """从回环模型接收端核对在途搜索进程的 argv 和 PTY。@return 脱敏进程证据。"""
    for child in Path("/proc").iterdir():
        if not child.name.isdecimal():
            continue
        try:
            argv = (child / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if not any(arg.startswith(b"--name=gateway-tools-") for arg in argv):
            continue
        if b"--tools" not in argv or argv[argv.index(b"--tools") + 1] != b"WebSearch":
            continue
        assert b"-p" not in argv and b"--print" not in argv
        tty, binary = check_output([executable, "-c",
                                    "import os,sys;print(os.readlink(sys.argv[1]));print(os.readlink(sys.argv[2]))",
                                    str(child / "fd/0"), str(child / "exe")],
                                   user=1001, group=1001, extra_groups=[], text=True).splitlines()
        assert tty.startswith("/dev/pts/") and binary == str(CLI), (tty, binary)
        return {"tty": tty, "pid": int(child.name), "enabled_tools": ["WebSearch"]}
    raise AssertionError("模型收到请求时没有原版 WebSearch PTY")


def model_reply(body, homes, final, *, case, process_proof, pending_owner, release_model):
    """根据实收请求驱动真实客户端工具。@param body 实收请求。@param homes 外层终端目录。
    @param final 缺省回复。@param case 验收场景。@param process_proof 受管 PTY 观测。
    @param pending_owner 主轮已送达等待更新入口授权的信号。
    @param release_model 放行暂停的模型。@return 原始响应。
    """
    tools = body.get("tools", [])
    searches = [tool for tool in tools if tool.get("type") == "web_search_20250305"]
    if searches:
        assert body["model"] == MODEL and len(searches) == len(tools) == 1
        process_proof.append(observe_search_process())
        if case in DOMAIN_FILTERS:
            field, rule = DOMAIN_FILTERS[case]
            assert searches[0][field] == [rule], searches
        if case == "provider-http-error":
            ModelEndpoint.response_kind.error = True
            return b'{"type":"error","error":{"type":"api_error","message":"isolated provider error"}}'
        if case in ZERO_CASES:
            assert body.get("tool_choice", {"type": "auto"}) == {"type": "auto"}
            return messages_response(body["model"], [{"type": "text", "text": NO_SEARCH_SUMMARY}], "end_turn", search_count=0)
        if case == "missing-receipt":
            return messages_response(body["model"], [], "end_turn", search_count=0)
        if case == "cancel":
            assert release_model.wait(30), "夹具未收到终端取消后的模型放行"
        if case in ("max", "overflow"):
            assert searches[0]["max_uses"] == 1, searches
        urls = (URL, SUFFIX)
        if case in ("allow-path", "block-path"):
            urls = (PATH_URL, PATH_OTHER, PATH_DOT, SUFFIX)
        results = [{"type": "web_search_result", "title": TITLE if url in (URL, PATH_URL) else "其它来源", "url": url,
                    "encrypted_content": "fixture", "page_age": None} for url in urls]
        count = 2 if case == "overflow" else 1
        content = []
        for index in range(count):
            identifier = SOURCE_ID if index == 0 else SOURCE_ID + "_2"
            content.extend([
                {"type": "server_tool_use", "name": "web_search", "id": identifier, "input": {"query": QUERY}},
                {"type": "web_search_tool_result", "tool_use_id": identifier, "content": results},
            ])
        if case == "empty":
            content[1]["content"] = []
            # 同样的错误文案可以出现在模型摘要中，公开结果仍应是空数组。
            content.append({"type": "text", "text": ERROR_TEXT})
        elif case in UNAVAILABLE_CASES:
            content[1]["content"] = {"type": "web_search_tool_result_error", "error_code": "unavailable"}
            ModelEndpoint.response_kind.omit_request_id = case == NO_REQUEST_ID
            count = int(case == NO_REQUEST_ID)
        elif case == "incomplete-receipt":
            content[1] = {"type": "text", "text": ERROR_TEXT}
            count = 0
        elif case in ("sse", "json"):
            content.append({"type": "text", "text": SEARCH_SUMMARY})
        return messages_response(body["model"], content, "end_turn", search_count=count)

    blocks = current_user_blocks(body["messages"])
    for block in blocks:
        if block.get("tool_use_id") == READ_ID:
            assert NOTE in json.dumps(block, ensure_ascii=False)
            return messages_response(body["model"], [{"type": "text", "text": READ_DONE}], "end_turn")
    texts = [block.get("text", "") for block in blocks]
    if any(READ_PROMPT in text for text in texts) and any(t["name"] == "Read" for t in tools):
        note = homes[0] / "work/fixture-note.txt"
        return messages_response(body["model"], [
            {"type": "tool_use", "id": READ_ID, "name": "Read", "input": {"file_path": str(note)}},
        ], "tool_use")
    if any(block.get("tool_use_id") == OUTER_TOOL_ID for block in blocks):
        return messages_response(body["model"], [{"type": "text", "text": CONTINUED}], "end_turn")
    if any(PROMPT in text for text in texts) and any(t["name"] == "WebSearch" for t in tools):
        if case == "revoked":
            pending_owner.set()
            assert release_model.wait(30), "主轮等待核对原账号授权变化超时"
        arguments = {"query": QUERY}
        if case in DOMAIN_FILTERS:
            field, rule = DOMAIN_FILTERS[case]
            arguments[field] = [rule]
        return messages_response(body["model"], [
            {"type": "tool_use", "id": OUTER_TOOL_ID, "name": "WebSearch", "input": arguments},
        ], "tool_use")
    return messages_response(body["model"], [{"type": "text", "text": final}], "end_turn")


def observed_content(observation):
    """读原版外层实际收到的 Messages。@param observation 原始响应记录。@return 聚合后的消息。"""
    if not observation["stream"]:
        return json.loads(observation["reply"])
    aggregate = MessageJSON(1024 * 1024)
    for line in observation["reply"].splitlines():
        if line.startswith("data: "):
            aggregate.add(json.loads(line[6:]))
    return json.loads(aggregate.finish())


def client_check(manage, token, account_id, received, homes, final, deliveries, *, baseline, case, process_proof,
                 pending_owner, release_model):
    """由外层 PTY 触发并检查 WebSearch 回执。@param manage 本地管理接口。
    @param token 公开入口令牌。@param account_id 账号 ID。@param received 实收模型请求。
    @param homes 隔离终端目录。@param final 夹具默认回复。@param deliveries 模型代理记录。
    @param baseline 是否要求旧拒绝。@param case 验收场景。@param process_proof 受管 PTY 观测。
    @param pending_owner 主轮已送达等待更新入口授权的信号。@param release_model 放行暂停的模型。@return 脱敏结果。
    """
    (home,) = homes
    current = manage("PUT", f"accounts/{account_id}", {"tui_cli_version": "2.1.293"})
    assert current["tui_cli_version"] == "2.1.293"
    separate = ""
    if case == "foreign":
        separate = manage("POST", "tokens", {"name": "其它账号范围", "allowed_accounts": "999999"})["token"]
    if case == "revoked":
        token = manage("POST", "tokens", {"name": "撤回原账号授权的主体", "allowed_accounts": str(account_id)})["token"]
        (owner_id,) = [item["id"] for item in manage("GET", "tokens")["data"] if item["token"] == token]
    observer = Path(__file__).with_name("fixtures") / "native_model_send/websearch_pty_observer.cjs"
    evidence = home / "search-wire.jsonl"

    def launch(command, *, env, **options):
        return Popen(command, env={**env, "BUN_OPTIONS": "--preload=" + str(observer),
                                   "FLOWER_SEARCH_CASE": case, "FLOWER_SEARCH_WIRE": str(evidence),
                                   "FLOWER_SEARCH_FOREIGN": separate, "CLAUDE_CODE_MAX_RETRIES": "0",
                                   "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1"}, **options)

    session = str(uuid4())
    with patch.object(pty, "Popen", launch):
        terminal = Terminal(CLI, home, session, ORIGIN, token, which("setsid"), model=MODEL, tools="WebSearch,Read",
                            extra_args=("--allowedTools", "WebSearch,Read", "--permission-mode", "dontAsk"))
    try:
        wait_for(lambda: Path(f"/proc/{terminal.process.pid}/fd/0").readlink().as_posix().startswith("/dev/pts/"),
                 "外层原版进程未连接 PTY")
        terminal.submit(PROMPT + " 请用 WebSearch 查询指定来源。")
        if case == "revoked":
            # 首个模型请求已走原账号。保留同一令牌身份，仅在搜索发出前收回该账号授权。
            assert pending_owner.wait(30), "原主体的主轮未到达隔离模型"
            restricted = manage("PUT", f"tokens/{owner_id}", {"blocked_accounts": str(account_id)})
            assert restricted["blocked_accounts"] == str(account_id)
            release_model.set()
        projects = home / "home/.claude/projects"
        if case == "cancel":
            wait_for(lambda: process_proof, "隔离模型未收到待取消的原版搜索", timeout=45)
            child = Path("/proc") / str(process_proof[0]["pid"])
            write(terminal.master, b"\x1b")
            wait_for(lambda: not child.exists(), "取消后搜索进程仍占用账号名额", timeout=20)
            release_model.set()
            path, = projects.glob(f"*/{session}.jsonl")
            (home / "work/fixture-note.txt").write_text(NOTE)
            terminal.submit(READ_PROMPT + " 请读取此目录中的便签。")
            wait_for(lambda: READ_DONE in path.read_text(), "取消后原会话的 Read 无法回填", timeout=45)
            return {"case": case, "outer_pty": True, "inner_pty": process_proof, "inner_model_posts": 1,
                    "cancelled_inner_pty": True, "read_after_search": True}
        wait_for(evidence.is_file, "原版工具未发出可核对的搜索请求", timeout=45)
        (wire,) = [json.loads(line) for line in evidence.read_text().splitlines()]
        posted = [body for _, body, _ in received
                  if any(t.get("type") == "web_search_20250305" for t in body.get("tools", []))]
        assert len(posted) == len(process_proof)
        report = {"baseline": baseline, "case": case, "outer_pty": True, "status": wire["status"],
                  "inner_model_posts": len(posted), "inner_pty": process_proof}
        if case in DOMAIN_FILTERS:
            field, rule = DOMAIN_FILTERS[case]
            assert wire["tool"][field] == [rule]
            report[field] = wire["tool"][field]
        if baseline or case in INPUT_REJECTIONS:
            expected = "direct_input_unsupported" if baseline else "invalid_web_search"
            assert wire["status"] == (422 if baseline else 400) and not posted, report
            assert json.loads(wire["reply"])["error"]["code"] == expected, wire["reply"]
        elif case == "foreign":
            assert wire["status"] in (400, 403, 503) and not posted, report
        elif case == "revoked":
            assert wire["status"] == 400 and not posted, report
            error = json.loads(wire["reply"])["error"]
            assert error["message"] == "工具结果的原账号已超出入口授权范围", error
        elif case in ("overflow", "provider-http-error", "missing-receipt", "incomplete-receipt"):
            assert wire["status"] == (503 if case == "provider-http-error" else 502) and len(posted) == 1, report
        else:
            assert wire["status"] == 200 and len(posted) == 1, report
            def finished():
                item = manage("GET", "request-diagnostics/" + wire["requestId"])
                return item if item["request"].get("finished_at") else None

            detail = fixture.wait_for(finished)
            attempt, = detail["attempts"]
            assert attempt["account_id"] == account_id and attempt["context"]["kernel_version"] == "2.1.293"
            assert attempt["context"]["tui_body_source"] == "interactive_cli"
            assert detail["request"]["context"]["tui_confirmed_model_responses"] == 1
            response = observed_content(wire)
            texts = [block["text"] for block in response["content"] if block["type"] == "text"]
            expected_text = {"sse": [SEARCH_SUMMARY], "json": [SEARCH_SUMMARY], "empty": [ERROR_TEXT],
                             "zero": [NO_SEARCH_SUMMARY], "zero-json": [NO_SEARCH_SUMMARY]}.get(case, [])
            assert texts == expected_text, response["content"]
            tool_blocks = [block for block in response["content"] if block["type"] != "text"]
            usage = response["usage"]
            report.update(format="sse" if wire["stream"] else "json", usage=usage, account_id=account_id, model=response["model"])
            if texts:
                report["summary"] = texts
            if case in ZERO_CASES:
                assert not tool_blocks and usage["server_tool_use"]["web_search_requests"] == 0
            else:
                call, result = tool_blocks
                assert call["type"] == "server_tool_use" and call["name"] == "web_search" and call["input"] == {"query": QUERY}
                assert result["type"] == "web_search_tool_result" and result["tool_use_id"] == call["id"] == SOURCE_ID
                if case in UNAVAILABLE_CASES:
                    assert result["content"] == {"type": "web_search_tool_result_error", "error_code": "unavailable"}
                    assert usage["server_tool_use"]["web_search_requests"] == int(case == NO_REQUEST_ID)
                else:
                    expected = {"allow": [URL], "block": [SUFFIX], "empty": [], "allow-path": [PATH_URL],
                                "block-path": [PATH_OTHER, PATH_DOT, SUFFIX]}.get(case, [URL, SUFFIX])
                    assert [source["url"] for source in result["content"]] == expected
                    assert [source["title"] for source in result["content"]] == [
                        TITLE if url in (URL, PATH_URL) else "其它来源" for url in expected]
                    assert usage["server_tool_use"]["web_search_requests"] == 1
                report["tool_use_id"] = call["id"]
                if case in ("empty", "allow-path", "block-path", *UNAVAILABLE_CASES):
                    report["search_result"] = result["content"]
            if case not in UNAVAILABLE_CASES:
                assert (usage["input_tokens"], usage["output_tokens"]) == (11, 7)

        if case not in ("json", "zero-json", "revoked"):
            wait_for(lambda: terminal.completed() == 1, "外层搜索回合未结束", timeout=45)
            path, = projects.glob(f"*/{session}.jsonl")
            wait_for(lambda: CONTINUED in path.read_text(), "原会话未收到搜索工具回填")
            report["continued"] = True
            if case in ("sse", "empty", "zero", *UNAVAILABLE_CASES) and not baseline:
                rows = [json.loads(line) for line in path.read_text().splitlines()]
                (row,) = [row for row in rows if isinstance(row.get("toolUseResult"), dict)
                          and row["toolUseResult"].get("query") == QUERY]
                receipt = row["toolUseResult"]
                assert receipt["searchCount"] == int(case != "zero"), receipt
                if case in UNAVAILABLE_CASES:
                    assert receipt["results"] == [ERROR_TEXT], receipt
                elif case == "empty":
                    assert receipt["results"] == [{"tool_use_id": SOURCE_ID, "content": []}, ERROR_TEXT], receipt
                elif case == "zero":
                    assert receipt["results"] == [NO_SEARCH_SUMMARY], receipt
                else:
                    assert receipt["results"][0]["tool_use_id"] == SOURCE_ID
                    assert receipt["results"][0]["content"][0] == {"url": URL, "title": TITLE}
                    assert receipt["results"][-1] == SEARCH_SUMMARY
                (tool_result,) = [block for block in row["message"]["content"] if block.get("tool_use_id") == OUTER_TOOL_ID]
                assert tool_result["type"] == "tool_result" and "is_error" not in tool_result, tool_result
                report["outer_search_count"] = receipt["searchCount"]
                report["outer_tool_result_has_is_error"] = "is_error" in tool_result
            if case == "sse" and not baseline:
                (home / "work/fixture-note.txt").write_text(NOTE)
                terminal.submit(READ_PROMPT + " 请读取此目录中的便签。")
                wait_for(lambda: READ_DONE in path.read_text(), "同一外层会话的普通 Read 未回填", timeout=45)
                report["read_after_search"] = True
        return report
    finally:
        release_model.set()
        terminal.cleanup()


def main():
    """在只有回环网络的临时容器运行公开入口对照。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True, type=Path)
    parser.add_argument("--sender", required=True, type=Path)
    parser.add_argument("--baseline-source", type=Path)
    parser.add_argument("--case", choices=CASES, default="sse")
    args = parser.parse_args()
    assert Path("/.dockerenv").is_file() and {name for _, name in if_nameindex()} == {"lo"}
    with CLI.open("rb") as program:
        assert file_digest(program, "sha256").hexdigest() == CLI_SHA256
    assert check_output([CLI, "--version"], text=True).split()[0] == "2.1.293"
    module_path.insert(0, str(fixture.ROOT / "services/orchestrator"))
    fixture.install_source(args.baseline_source or fixture.ROOT, trace_startup=True)

    process_proof = []
    pending_owner = Event()
    release_model = Event()
    check = partial(client_check, baseline=args.baseline_source is not None, case=args.case,
                    process_proof=process_proof, pending_owner=pending_owner, release_model=release_model)
    model = partial(model_reply, case=args.case, process_proof=process_proof, pending_owner=pending_owner,
                    release_model=release_model)
    with TemporaryDirectory(prefix="websearch-pty-") as temporary, patch.multiple(
        fixture, STOCK_POLICIES=("append",), stock_model_reply=model, verify_stock_client=check,
        observe_stock_delivery=observe_stock_proxy, QuietHandler=ModelEndpoint,
    ):
        result = fixture.verify(args.gateway, args.sender, Path(temporary), installed_runtime=True, stock_client=True,
                                trace_startup=True, stock_managed_policy=install_stock_policy)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
