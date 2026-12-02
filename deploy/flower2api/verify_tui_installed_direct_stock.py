"""在内置直发候选上核对真实外部 Claude Code 的实时文本及工具回执。"""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from functools import partial
from gzip import decompress
from hashlib import file_digest, sha256
from http.client import HTTPConnection, IncompleteRead
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
from shlex import join
from shutil import copy2, copytree
from socket import if_nameindex
from sqlite3 import connect
from ssl import DER_cert_to_PEM_cert
from subprocess import PIPE, Popen, TimeoutExpired, run
from sys import executable, path as module_path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic_ns, sleep
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import verify_tui_cold_history as fixture
import verify_tui_core_http_hook as core
from fixtures.native_model_send.direct_egress_identity import model_body_identity
from fixtures.native_model_send.socket_owner import owns_socket
from fixtures.native_model_send.stock_messages import CLI, INSTRUCTION, NOTE, QUESTION, TOOL_ID, _tool_blocks, _user_texts
from tui_cache_policy import direct_run_ttl, model_body
from tui_messages import wire_events


TEXT_A = "A：先读到这段。"
TEXT_B = "B：这是模型放行后的结尾。"
MIDDLE_A = "第二个工具之前"
MIDDLE_B = "的独立说明。"
ARGS_A = '{"file_path":'
SECOND_TOOL_ID = "toolu_stock_read_second_fixture"
SECOND_NOTE = "第二个调用独立读取的合成便签。"
SECOND_FILE = "fixture-second-note.txt"
BASH_ID = "toolu_stock_bash_cache_fixture"
BASH_QUESTION = "请执行一次合成便签查询并回答。"
AGENT_ID = "toolu_ttl_agent_fixture"
AGENT_NAME = "cache-probe"
AGENT_QUESTION = "请委派已授权的隔离助手核对固定说明。"
CHILD_QUESTION = "核对这条独立的合成说明。"
INTERRUPTED_TOOL_ID = "toolu_interrupted_cold_fixture"
STOCK_TOOLS = {"read": ("Read",), "mixed": ("Read",), "mixed-distinct": ("Glob", "Read"),
               "mixed-interleaved": ("Glob", "Read")}
MIXED_CASES = {"mixed", "mixed-distinct", "mixed-interleaved"}


class ModelTimes:
    """以接收端实际写入记录模型首帧和尾帧。"""

    def __init__(self, *, mixed=False):
        """初始化各笔流的时点。@param mixed 是否额外暂停在首个工具参数中途。@return 无。"""
        self.posts = []
        self.prefix = Event()
        self.release = Event()
        self.released_ns = None
        self.mixed = mixed
        self.tool_prefix = Event()
        self.tool_release = Event()
        self.model_tool_prefix_ns = None
        self.tool_released_ns = None
        self.client_tool_prefix_ns = None

    def prepare(self, wire):
        """保留模型的原始长度。@param wire 合成模型消息。@return 原始字节。"""
        return wire

    def write(self, handler, wire):
        """分别写出首帧与后续数据。@param handler 模型连接。@param wire 合成模型消息。@return 无。"""
        first, start, delta, tail = wire.split(b"\n\n", 3)
        handler.wfile.write(first + b"\n\n")
        handler.wfile.flush()
        first_ns = monotonic_ns()
        handler.wfile.write(start + b"\n\n" + delta + b"\n\n")
        handler.wfile.flush()
        if not self.posts:
            self.prefix.set()
            assert self.release.wait(30)
            if self.mixed:
                frames = list(wire_events(BytesIO(tail)))
                (boundary,) = [index for index, (_, event) in enumerate(frames)
                               if event.get("index") == 1 and event.get("delta", {}).get("partial_json") == ARGS_A]
                handler.wfile.write(b"".join(raw for raw, _ in frames[:boundary + 1]))
                handler.wfile.flush()
                self.model_tool_prefix_ns = monotonic_ns()
                self.tool_prefix.set()
                assert self.tool_release.wait(30)
                tail = b"".join(raw for raw, _ in frames[boundary + 1:])
        handler.wfile.write(tail)
        handler.wfile.flush()
        self.posts.append({"model_first_frame_ns": first_ns, "model_end_ns": monotonic_ns()})


def model_reply(body, homes, final, *, case):
    """只为实收声明了 Read 的首轮返回真实客户端可执行工具。
    @param body 隔离模型输入。@param homes 外部客户端工作区。@param final 最终答复。
    @param case 本次外部 CLI 场景。@return 模型事件。
    """
    if not _tool_blocks(body, "tool_result") and case in STOCK_TOOLS:
        assert sorted(tool["name"] for tool in body["tools"]) == list(STOCK_TOOLS[case]), body["tools"]
        (home,) = homes
        if case in MIXED_CASES:
            return mixed_model_reply(_mixed_blocks(home, case))
        arguments = {"file_path": str(home / "fixture-note.txt")}
        wire = fixture.message_sse({"type": "tool_use", "id": TOOL_ID, "name": "Read", "input": arguments},
                                   "tool_use", "msg_stock_direct_read")
        field, a = "partial_json", ARGS_A
        b = fixture.encoded(arguments).decode().removeprefix(a)
    elif case == "text":
        wire = fixture.message_sse({"type": "text", "text": TEXT_A + TEXT_B}, "end_turn", "msg_stock_direct_done")
        field, a, b = "text", TEXT_A, TEXT_B
    else:
        return fixture.message_sse({"type": "text", "text": final}, "end_turn", "msg_stock_direct_done")
    events = [event for _, event in wire_events(BytesIO(wire)) if event is not None]
    delta = events[2]
    chunks = [{**delta, "delta": {**delta["delta"], field: part}} for part in (a, b)]
    return b"".join(map(fixture.frame, [*events[:2], *chunks, *events[3:]]))


def stock_calls(home, case):
    """返回外部客户端将执行的调用。@param home 合成便签目录。@param case 场景。@return 工具块。"""
    calls = [{"type": "tool_use", "id": TOOL_ID, "name": "Read", "input": {"file_path": str(home / "fixture-note.txt")}}]
    if case in MIXED_CASES:
        second_name, arguments = ("Glob", {"pattern": SECOND_FILE, "path": str(home)}) if "Glob" in STOCK_TOOLS[case] else (
            "Read", {"file_path": str(home / SECOND_FILE)},
        )
        calls.append({"type": "tool_use", "id": SECOND_TOOL_ID, "name": second_name, "input": arguments})
    return calls


def _mixed_blocks(home, case):
    result = [{"type": "text", "text": TEXT_A + TEXT_B}, *stock_calls(home, case)]
    if case == "mixed-interleaved":
        result.insert(2, {"type": "text", "text": MIDDLE_A + MIDDLE_B})
    return result


def _mixed_fragments(block):
    if block["type"] == "text":
        text = block["text"]
        prefix = TEXT_A if text.startswith(TEXT_A) else MIDDLE_A
        return "text", [prefix, text.removeprefix(prefix)]
    encoded = fixture.encoded(block["input"]).decode()
    key, separator, value = encoded.partition(":")
    return "partial_json", [key + separator, value]


def mixed_model_reply(blocks):
    """逐块输出前导文本和两次工具调用。@param blocks 合成块。@return 有序 SSE 字节。"""
    events = []
    for index, block in enumerate(blocks):
        wire = fixture.message_sse(block, "tool_use", "msg_stock_direct_mixed")
        start, begin, delta, end, reason, stop = [event for _, event in wire_events(BytesIO(wire))]
        if not events:
            events.append(start)
        delta_field, fragments = _mixed_fragments(block)
        events.extend([{**begin, "index": index}, *({**delta, "index": index,
            "delta": {**delta["delta"], delta_field: part}} for part in fragments), {**end, "index": index}])
    return b"".join(map(fixture.frame, [*events, reason, stop]))


def observe_delivery(digest, model_peer, proxy_peer, proxy_port, sender_pid):
    """从实际模型 TCP 对端查回本次许可和原版 CLI 套接字。
    @param digest 模型实收摘要。@param model_peer 模型端对端端口。@param proxy_peer 账号代理对端。
    @param proxy_port 所选账号代理。@param sender_pid 账号发送器 PID。@return 逐笔出站归属。
    """
    tunnels = map(json.loads, Path("/tmp/flower-direct-tunnels.jsonl").read_text().splitlines())
    (tunnel,) = (entry for entry in tunnels if entry["account_proxy_peer_port"] == proxy_peer)
    assert tunnel["account_proxy_port"] == proxy_port
    cli_pid = tunnel["cli_pid"]
    assert cli_pid != sender_pid and owns_socket(cli_pid, tunnel["inode"])
    assert not owns_socket(sender_pid, tunnel["inode"])
    permit = json.loads(Path("/tmp/flower-direct-permits.jsonl").read_text().splitlines()[-1])
    assert permit["allowed"] is True and permit["cli_pid"] == cli_pid
    return {"permit": permit, "tunnel": tunnel, "model_peer_port": model_peer, "model_body_sha256": digest,
            "connection_owner": "interactive_cli", "sender_pid": sender_pid}


def _observe_ingress(stack, requests, *, before_send=None, on_event=None):
    class ClientObserver(fixture.QuietHandler):
        """透明转送外部官方客户端的 HTTP 请求，记录公开回包时点。"""

        def do_POST(self):
            """通过真实网关转交请求和响应。@return 无。"""
            wire = self.rfile.read(int(self.headers["Content-Length"]))
            body = decompress(wire) if self.headers.get("Content-Encoding") == "gzip" else wire
            messages = urlsplit(self.path).path == "/v1/messages"
            incoming = json.loads(body) if messages else None
            if messages and before_send is not None:
                before_send(incoming, self.headers)
            with closing(HTTPConnection("127.0.0.1", 18090, timeout=135 if on_event is not None else 40)) as connection:
                connection.request("POST", self.path, wire, dict(self.headers.items()))
                response = connection.getresponse()
                timing = {"public_response_headers_ns": monotonic_ns()}
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in {"transfer-encoding", "content-length", "connection", "server", "date"}:
                        self.send_header(name, value)
                self.send_header("Connection", "close")
                self.end_headers()
                public = bytearray()
                if response.getheader("content-type", "").startswith("text/event-stream"):
                    try:
                        for raw, event in wire_events(response):
                            if event is not None and "public_first_data_ns" not in timing:
                                timing["public_first_data_ns"] = monotonic_ns()
                            public.extend(raw)
                            self.wfile.write(raw)
                            self.wfile.flush()
                            if event is not None and on_event is not None:
                                on_event(event)
                    except IncompleteRead:
                        if on_event is None:
                            raise
                        timing["interrupted"] = True
                else:
                    public.extend(response.read())
                    self.wfile.write(public)
                if messages:
                    request_id = response.getheader("x-cc2api-request-id")
                    requests.append((incoming, sha256(body).hexdigest(), response.status, request_id, timing, bytes(public)))
                    if on_event is not None:
                        fixture.startup_event("stock_interrupted_public_result", request_id=request_id,
                                              status=response.status, stream=incoming.get("stream"),
                                              max_tokens=incoming.get("max_tokens"))

    return fixture.serve(stack, ThreadingHTTPServer(("127.0.0.1", 0), ClientObserver))


def _tool_hook_settings(home, declared):
    hook = home / "tool-execution.py"
    hook.write_text("""from pathlib import Path
import json
import sys

row = json.load(sys.stdin)
assert row['hook_event_name'] == 'PostToolUse'
with Path(__file__).with_suffix('.jsonl').open('a') as log:
    log.write(json.dumps({key: row[key] for key in ('tool_name', 'tool_use_id', 'tool_input')}) + '\\n')
""")
    settings = home / "tool-hooks.json"
    settings.write_bytes(fixture.encoded({"hooks": {"PostToolUse": [{
        "matcher": "|".join(declared), "hooks": [{"type": "command", "command": join([executable, str(hook)])}],
    }]}}))
    return settings


def _run_client(home, token, endpoint, prompt, case, model_times):
    declared = ",".join(STOCK_TOOLS.get(case, ()))
    tools = ["--tools", declared, "--allowedTools", declared] if declared else ["--tools", ""]
    if case in MIXED_CASES:
        tools.extend(["--settings", str(_tool_hook_settings(home, STOCK_TOOLS[case]))])
    command = [CLI, "--print", "--model", fixture.MODEL, "--no-session-persistence", *tools,
               "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--system-prompt", INSTRUCTION, prompt]
    environment = {
        "HOME": str(home), "PATH": os.defpath, "LANG": "C.UTF-8", "TERM": "dumb",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_PROMPT_CACHING": "1",
        "ANTHROPIC_API_KEY": token, "ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_DEFAULT_HAIKU_MODEL": fixture.MODEL,
    }
    first, first_tool = Event(), Event()
    fragments, stream_events = [], []
    field, prefix = ("partial_json", ARGS_A) if case == "read" else ("text", TEXT_A)

    def read_output(pipe):
        rows = []
        for line in pipe:
            row = json.loads(line)
            rows.append(row)
            if row.get("type") != "stream_event":
                continue
            event = row["event"]
            stream_events.append(event)
            delta = event.get("delta", {})
            if case in MIXED_CASES and event.get("index") == 1 and delta.get("partial_json") == ARGS_A:
                model_times.client_tool_prefix_ns = monotonic_ns()
                first_tool.set()
            if event["type"] == "content_block_delta" and field in delta:
                fragments.append({"fragment": delta[field], "monotonic_ns": monotonic_ns()})
                if delta[field] == prefix:
                    first.set()
        return rows

    with Popen(command, cwd=home, env=environment, stdout=PIPE, stderr=PIPE, text=True) as process:
        with ThreadPoolExecutor(max_workers=2) as readers:
            output = readers.submit(read_output, process.stdout)
            error = readers.submit(process.stderr.read)
            observed = None
            try:
                if case != "error":
                    observed = model_times.prefix.wait(25) and first.wait(8)
            finally:
                model_times.released_ns = monotonic_ns()
                model_times.release.set()
            if case in MIXED_CASES:
                try:
                    if model_times.tool_prefix.wait(8):
                        first_tool.wait(8)
                finally:
                    model_times.tool_released_ns = monotonic_ns()
                    model_times.tool_release.set()
            try:
                process.wait(timeout=35)
            except TimeoutExpired:
                process.kill()
                raise
            return process.returncode, output.result(), error.result(), fragments, observed, stream_events


def check(manage, token, account_id, received, homes, final, deliveries, *, case, model_times):
    """关联外部原版答复、网关预留及同次模型收件。
    @param manage 管理入口。@param token 合成凭据。@param account_id 所选账号。@param received 实收列表。
    @param homes 外部 CLI 工作区。@param final 预期答复。@param deliveries 模型端归属。
    @param case 外部客户端场景。@param model_times 模型写出时点。@return 结构化验收证据。
    """
    requests = []
    (home,) = homes
    home.mkdir(mode=0o700)
    (home / "fixture-note.txt").write_text(NOTE + "\n")
    if case in MIXED_CASES:
        (home / SECOND_FILE).write_text(SECOND_NOTE + "\n")
    prompt = fixture.REJECT_MODEL_REQUEST if case == "error" else QUESTION
    with ExitStack() as stack:
        observer = _observe_ingress(stack, requests)
        exit_code, events, error, fragments, prefix_observed, stream_events = _run_client(
            home, token, f"http://127.0.0.1:{observer.server_port}", prompt, case, model_times,
        )

    request_summary = [(status, request_id) for _, _, status, request_id, _, _ in requests]
    assert requests and len(requests) == len(received), (case, request_summary, len(received), error)
    result, = (event for event in events if event.get("type") == "result")
    if case == "error":
        assert result["is_error"], result
    else:
        assert len(requests) == (2 if case in STOCK_TOOLS else 1), (
            case, request_summary, len(received), fragments, events[-3:], error,
        )
        expected = TEXT_A + TEXT_B if case == "text" else final
        assert exit_code == 0 and result["result"] == expected and result["is_error"] is False, result
        assert prefix_observed and fragments[0]["monotonic_ns"] < model_times.released_ns, (
            case, request_summary, fragments, model_times.released_ns,
        )
        if case == "text":
            assert [item["fragment"] for item in fragments] == [TEXT_A, TEXT_B], fragments
        usage = result["usage"]
        assert (usage["input_tokens"], usage["output_tokens"]) == (10 * len(received), 8 * len(received)), usage
    actual_tool_calls = 0
    if case == "read":
        (offered,) = _tool_blocks(requests[1][0], "tool_use")
        (receipt,) = _tool_blocks(requests[1][0], "tool_result")
        assert offered["id"] == receipt["tool_use_id"] == TOOL_ID and offered["name"] == "Read"
        assert offered["input"] == {"file_path": str(home / "fixture-note.txt")}
        assert json.loads("".join(item["fragment"] for item in fragments)) == offered["input"]
        assert not receipt.get("is_error") and json.dumps(receipt["content"], ensure_ascii=False).count(NOTE) == 1
        (model_receipt,) = _tool_blocks(received[1][1], "tool_result")
        assert model_receipt["tool_use_id"] == TOOL_ID
        assert json.dumps(model_receipt["content"], ensure_ascii=False).count(NOTE) == 1
        actual_tool_calls = 1
    if case in MIXED_CASES:
        expected = stock_calls(home, case)
        expected_blocks = _mixed_blocks(home, case)
        assert model_times.client_tool_prefix_ns is not None, fragments
        assert (model_times.released_ns < model_times.model_tool_prefix_ns <= model_times.client_tool_prefix_ns
                < model_times.tool_released_ns <= model_times.posts[0]["model_end_ns"])
        offered = _tool_blocks(requests[1][0], "tool_use")
        assert [{key: call[key] for key in ("type", "id", "name", "input")} for call in offered] == expected, offered
        first_events = stream_events[:next(i + 1 for i, event in enumerate(stream_events) if event["type"] == "message_stop")]
        assert [event["content_block"]["type"] for event in first_events if event["type"] == "content_block_start"] == [
            block["type"] for block in expected_blocks
        ], first_events
        assert [event["index"] for event in first_events if event["type"] == "content_block_stop"] == list(
            range(len(expected_blocks))
        ), first_events
        assert first_events[-2]["delta"]["stop_reason"] == "tool_use"
        for i, block in enumerate(expected_blocks):
            start, = [event["content_block"] for event in first_events
                      if event["type"] == "content_block_start" and event["index"] == i]
            empty = {"input": {}} if block["type"] == "tool_use" else {"text": ""}
            assert fixture.same_json_value(start, {**block, **empty}), start
            field, fragments_expected = _mixed_fragments(block)
            observed = [event["delta"][field] for event in first_events
                        if event["type"] == "content_block_delta" and event["index"] == i]
            assert observed == fragments_expected, observed
        receipt_history = {}
        for stage, document in (("client", requests[1][0]), ("model", received[1][1])):
            if case == "mixed-interleaved":
                assistant = [{"type": "text", "text": block["text"]} if block["type"] == "text"
                             else {key: block[key] for key in ("type", "id", "name", "input")}
                             for row in document["messages"] if row["role"] == "assistant"
                             for block in row["content"] if block["type"] in ("text", "tool_use")]
                texts = [block for block in expected_blocks if block["type"] == "text"]
                grouped = [*texts, *expected]
                assert fixture.same_json_value(assistant, grouped) or (
                    stage == "model" and fixture.same_json_value(assistant, expected_blocks)
                ), (stage, assistant)
                receipt_history[stage] = [block["type"] for block in assistant]
            results = _tool_blocks(document, "tool_result")
            assert len(results) == len(expected), results
            for call, note in zip(expected, (NOTE, SECOND_FILE if "Glob" in STOCK_TOOLS[case] else SECOND_NOTE), strict=True):
                (result_block,) = [block for block in results if block["tool_use_id"] == call["id"]]
                assert not result_block.get("is_error")
                assert json.dumps(result_block["content"], ensure_ascii=False).count(note) == 1, result_block
        executions = [json.loads(line) for line in (home / "tool-execution.jsonl").read_text().splitlines()]
        assert sorted(executions, key=lambda row: row["tool_use_id"]) == [
            {"tool_name": call["name"], "tool_use_id": call["id"], "tool_input": call["input"]} for call in expected
        ], executions
        actual_tool_calls = len(executions)

    attempts = []
    for (incoming, client_digest, status, request_id, timing, raw), (digest, body, tls) in zip(requests, received, strict=True):
        assert status == (400 if case == "error" else 200) and request_id, (status, request_id, raw)
        assert body["model"] == incoming["model"] == fixture.MODEL
        client_questions = sum(text.count(prompt) for text in _user_texts(incoming))
        model_questions = sum(text.count(prompt) for text in _user_texts(body))
        assert client_questions == model_questions == 1, (request_id, client_questions, model_questions)
        assert sum(block["text"].count(INSTRUCTION) for block in body["system"]) == 1, (request_id, "系统指令")
        assert sorted(tool["name"] for tool in body.get("tools", [])) == list(STOCK_TOOLS.get(case, ())), request_id

        def finished_detail():
            detail = manage("GET", f"request-diagnostics/{request_id}")
            return detail if detail["request"].get("finished_at") else None

        detail = fixture.wait_for(finished_detail)
        root = detail["request"]
        (attempt,) = detail["attempts"]
        reservation = root["context"]["tui_reservation_id"]
        assert root["context"]["tui_confirmed_model_responses"] == 1, root
        assert (attempt["account_id"], attempt["request_id"], attempt["attempt_id"]) == (account_id, request_id, reservation)
        context = attempt["context"]
        delivery = deliveries[digest]
        permit = delivery["permit"]
        actual_identity = model_body_identity(body)
        assert actual_identity["billing_cch"] not in (None, "00000"), actual_identity
        assert permit["reservation_id"] == reservation and permit["body_identity"] == {
            **actual_identity, "billing_cch": "00000",
        }, delivery
        if case == "error":
            assert json.loads(raw) == {"type": "error", "error": {"type": "api_error", "message": "本机模型返回 HTTP 400"}}
            assert (root["outcome"], root["error_stage"]) == ("upstream_rejected", "upstream_headers")
        else:
            assert context["tui_body_source"] == "interactive_cli", attempt
            public_events = [event for _, event in wire_events(BytesIO(raw)) if event is not None]
            usage, = (event["usage"] for event in public_events if event["type"] == "message_delta")
            assert (usage["input_tokens"], usage["output_tokens"]) == (10, 8), public_events
            assert (attempt["tokens"]["input_tokens"], attempt["tokens"]["output_tokens"]) == (10, 8), attempt
            times = model_times.posts[len(attempts)]
            timing = {**timing, **times}
            assert times["model_first_frame_ns"] <= timing["public_response_headers_ns"]
            assert timing["public_response_headers_ns"] <= timing["public_first_data_ns"]
            if not attempts:
                assert timing["public_first_data_ns"] <= fragments[0]["monotonic_ns"]
                assert model_times.released_ns <= times["model_end_ns"]
        attempts.append({"request_id": request_id, "reservation_id": reservation, "http_status": status,
                         "client_body_sha256": client_digest, "model_body_sha256": digest, "model_tls": tls,
                         "body_source": context.get("tui_body_source"), "timing": timing, "delivery": delivery,
                         "attempt_usage": attempt["tokens"], "session_origin": context.get("tui_session_origin"),
                         "client_question_count": client_questions, "model_question_count": model_questions})

    assert len({item["reservation_id"] for item in attempts}) == len(attempts)
    if case in STOCK_TOOLS:
        assert [row["session_origin"] for row in attempts] == ["new_session", "live_process"], attempts
        assert len({(row["delivery"]["tunnel"]["cli_pid"], row["delivery"]["tunnel"]["inode"])
                    for row in attempts}) == 1, attempts
    return {"case": case, "model_posts": len(received), "client_tool_calls": actual_tool_calls,
            "client_result": result.get("result"), "client_usage": result.get("usage"), "client_fragments": fragments,
            "model_tail_released_ns": model_times.released_ns if prefix_observed else None,
            "attempts": attempts, "final_tls_capture": "unavailable",
            **({"first_client_events": first_events, "tool_ids": [call["id"] for call in expected],
                "tool_executions": executions, "receipt_history": receipt_history,
                "model_tool_prefix_ns": model_times.model_tool_prefix_ns,
                "client_tool_prefix_ns": model_times.client_tool_prefix_ns,
                "model_tool_tail_released_ns": model_times.tool_released_ns} if case in MIXED_CASES else {})}


def _default_tool(home, bash):
    if bash:
        return {"type": "tool_use", "id": BASH_ID, "name": "Bash",
                "input": {"command": join([executable, str(home / "fixture-bash.py")]), "description": "读取合成便签"}}
    return stock_calls(home, "read")[0]


def default_opus_reply(body, homes, final, *, bash=False):
    """发送结构化调用，随后返回含对照标签的纯文本。
    @param body 隔离模型收到的原版正文。@param homes 本轮外层 CLI 工作目录。@param final 固定结尾。
    @param bash 是否使用实际 Bash 查询。
    @return 通过原协议发送的 SSE 字节。
    """
    (home,) = homes
    tool = _default_tool(home, bash)
    if bash and body["model"] == fixture.MODEL:
        block, reason, identifier = {"type": "text", "text": final}, "end_turn", "msg_ttl_plain"
    elif _tool_blocks(body, "tool_result"):
        text = final + f'\n<invoke name="{tool["name"]}">仅用于对照的文本</invoke>'
        block, reason, identifier = {"type": "text", "text": text}, "end_turn", "msg_default_done"
    else:
        assert len(body["tools"]) > 1 and tool["name"] in {item["name"] for item in body["tools"]}
        block, reason, identifier = tool, "tool_use", "msg_default_tool"
    events = [event for _, event in wire_events(BytesIO(fixture.message_sse(block, reason, identifier)))]
    events[0]["message"]["model"] = body["model"]
    return b"".join(map(fixture.frame, events))


def install_stock_policy(temporary, binding):
    """在一次性断网容器安装正式插件和测试 CA。
    @param temporary 本次隔离目录。@param binding 合成账号绑定。@return 原版发送器的策略配置。
    """
    import tui_managed_policy as managed

    cert = Path("/usr/local/share/ca-certificates/flower-isolated-model.crt")
    cert.write_text(DER_cert_to_PEM_cert((temporary / "ca.der").read_bytes()))
    run(["update-ca-certificates"], capture_output=True, check=True)
    with patch.object(managed, "DEFAULT_MOD", Path("/opt/flower/tui/tui-direct-mod")):
        policy = managed.shipped_direct_policy(temporary, account_id=binding["account_id"],
                                              environment_id=binding["environment_id"])
    bundle = temporary / managed.DEFAULT_POLICY_DIRECTORY / policy["release_bundle"]
    settings = Path(managed.MANAGED_SETTINGS_PATH)
    marketplace = Path(managed.MANAGED_MARKETPLACE_PATH)
    settings.parent.mkdir(exist_ok=True)
    assert not settings.exists() and (not marketplace.exists() or not any(marketplace.iterdir()))
    copy2(bundle / "managed-settings.json", settings)
    copytree(bundle / "marketplace", marketplace, dirs_exist_ok=True)
    return policy


def observe_stock_proxy(digest, model_peer, proxy_peer, proxy_port, sender_pid):
    """绑定模型的实际接收连接和本次账号代理。
    @param digest 实收正文摘要。@param model_peer 模型对端。@param proxy_peer 代理对端。
    @param proxy_port 代理端口。@param sender_pid 发送器 PID。@return 实收连接证据。
    """
    return {"model_sha256": digest, "model_peer_port": model_peer, "proxy_peer_port": proxy_peer,
            "proxy_port": proxy_port, "sender_pid": sender_pid}


def _cache_ttls(blocks):
    return [block["cache_control"].get("ttl", "implicit-5m") for block in blocks
            if "cache_control" in block]


def _assert_automatic_cache(body, mode):
    # 顶层系统块由内层官方 CLI 生成。这里观察的 TTL 与外层已有断点的重写独立。
    markers = _cache_ttls(body.get("system", []))
    expected = {"off": {"implicit-5m", "5m", "1h"}, "5m": {"implicit-5m", "5m"}, "1h": {"1h"}}
    assert markers and set(markers) <= expected[mode], (mode, markers)
    return markers


def _direct_attempt(manage, account_id, request_id):
    def finished_detail():
        detail = manage("GET", "request-diagnostics/" + request_id)
        return detail if detail["request"].get("finished_at") else None

    detail = fixture.wait_for(finished_detail)
    (attempt,) = detail["attempts"]
    assert attempt["account_id"] == account_id and attempt["context"]["tui_body_source"] == "interactive_cli"
    assert detail["request"]["context"]["tui_confirmed_model_responses"] == 1
    return attempt


def _stock_environment(home, token, observer):
    return {"HOME": str(home), "PATH": os.defpath, "LANG": "C.UTF-8", "TERM": "dumb",
            "ANTHROPIC_API_KEY": token, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{observer.server_port}"}


def _check_ordinary_cache(manage, token, received, deliveries, cache_ttl, final):
    manage("PUT", "settings", {"cache_control_ttl_rewrite": cache_ttl})
    body = {"model": fixture.MODEL, "max_tokens": 128, "messages": [
        {"role": "user", "content": "无历史断点的普通首轮。"},
    ]}
    # 交叉检查已声明的断点仍在原历史位置，自动布局继续由 CLI 管理普通首轮。
    explicit = [{"role": "user", "content": [{"type": "text", "text": "保留明确断点。",
                                                "cache_control": {"type": "ephemeral", "ttl": "1h"}}]},
                {"role": "assistant", "content": "已记录上一轮。"}]
    proof = {}
    for phase, request in (("unmarked_first", body), ("explicit_history", {
            **body, "messages": [*explicit, *body["messages"]]})):
        before = len(received)
        _, raw, request_id = fixture.checked_messages(manage, token, request, {"x-session-id": str(uuid4())},
                                                       received, phase, trace_startup=True)
        ((digest, actual, _),) = received[before:]
        assert deliveries[digest] and json.loads(raw)["content"] == [{"type": "text", "text": final}]
        if phase == "unmarked_first":
            markers = _assert_automatic_cache(actual, cache_ttl)
        else:
            expected = {"type": "ephemeral", "ttl": "1h" if cache_ttl == "off" else cache_ttl}
            (position, slot, role, block), = fixture.observed_cache_breakpoints(actual)
            assert (position, slot, role, block["cache_control"]) == (0, 0, "user", expected)
            assert not _cache_ttls(actual.get("system", [])) and "cache_control" not in actual
            markers = [expected["ttl"]]
        proof[phase] = {"request_id": request_id, "cache_ttls": markers, "model_posts": 1}
    return proof


def check_default_opus(manage, token, account_id, received, homes, final, deliveries, *, cache_ttl="1h", bash=False, debug_capture=False):
    """核对完整的官方工具目录、一次执行和原 ID 回执。
    @param manage 管理入口。@param token 合成令牌。@param account_id 原账号。
    @param received 模型实际收件。@param homes 外层工具执行目录。@param final 预期结尾。
    @param deliveries 通过隔离代理关联的原发送连接。@param cache_ttl 平台设置。
    @param bash 是否验证一次本地 Bash 并在等待回执时切换设置。
    @param debug_capture 是否检查独立网关入口及头部处理。@return 脱敏验收结果。
    """
    requests = []
    (home,) = homes
    home.mkdir(mode=0o700)
    (home / "fixture-note.txt").write_text(NOTE + "\n")
    tool = _default_tool(home, bash)
    name, identifier = tool["name"], tool["id"]
    allowed = name
    changed = None
    if bash:
        program = home / "fixture-bash.py"
        program.write_text("from pathlib import Path\n"
                           f"Path(__file__).with_suffix('.called').touch(exist_ok=False)\nprint({NOTE!r})\n")
        allowed = f'Bash({tool["input"]["command"]})'
    settings = _tool_hook_settings(home, (name,))
    command = [CLI, "--print", "--model", "claude-opus-5-5", "--effort", "xhigh", "--no-session-persistence",
               "--allowedTools", allowed, "--settings", str(settings), "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--", BASH_QUESTION if bash else QUESTION]

    def switch_for_followup(body, _headers):
        nonlocal changed
        if _tool_blocks(body, "tool_result"):
            assert changed is None
            changed = "5m" if cache_ttl == "1h" else "1h"
            manage("PUT", "settings", {"cache_control_ttl_rewrite": changed})

    with ExitStack() as stack:
        observer = _observe_ingress(stack, requests, before_send=switch_for_followup if bash else None)
        environment = _stock_environment(home, token, observer)
        result = run(command, cwd=home, env=environment, stdout=PIPE, stderr=PIPE, timeout=85, text=True)
    assert result.returncode == 0 and len(received) == len(requests) == 2, (
        result.returncode, [(r[2], r[3]) for r in requests], len(received), result.stderr,
    )
    (completion,) = [event for line in result.stdout.splitlines()
                     if (event := json.loads(line)).get("type") == "result"]
    assert completion["result"] == final + f'\n<invoke name="{name}">仅用于对照的文本</invoke>'
    (receipt,) = _tool_blocks(requests[1][0], "tool_result")
    assert receipt["tool_use_id"] == identifier and not receipt.get("is_error"), receipt
    assert NOTE in json.dumps(receipt["content"], ensure_ascii=False), receipt
    (executed,) = [json.loads(line) for line in (home / "tool-execution.jsonl").read_text().splitlines()]
    assert executed["tool_name"] == name and executed["tool_use_id"] == identifier
    if bash:
        assert executed["tool_input"]["command"] == tool["input"]["command"] and program.with_suffix(".called").is_file()
        assert changed is not None
    else:
        assert executed["tool_input"] == tool["input"]
    attempts = []
    for (incoming, _, status, request_id, _, public), (digest, actual, tls) in zip(requests, received, strict=True):
        assert status == 200 and request_id and incoming["model"] == actual["model"] == "claude-opus-5-5"
        effective = model_body(incoming, {"ttl": cache_ttl, "sub2api": False, "adaptive": False}, native=True)
        for key in ("tools", "output_config", "context_management", "safeguards", "thinking", "max_tokens"):
            if key in effective:
                assert fixture.same_json_value(actual.get(key), effective[key]), key
        assert fixture.same_json_value(actual["messages"], effective["messages"])
        assert len(incoming["tools"]) > 1 and len(incoming["tools"]) == len(actual["tools"])
        assert model_body_identity(actual)["billing_cch"] not in (None, "00000")
        system_rows = [row for row in actual["messages"] if row["role"] == "system"]
        betas = deliveries[digest]["betas"]
        automatic_ttls = _assert_automatic_cache(actual, cache_ttl)
        assert system_rows and "per-turn-control-2026-07-01" in betas
        if "1h" in automatic_ttls:
            assert "extended-cache-ttl-2025-04-11" in betas
        if actual.get("safeguards"):
            assert "dangerous-tool-use-2026-09-03" in betas
        events = [event for _, event in wire_events(BytesIO(public)) if event is not None]
        calls = [event["content_block"]["id"] for event in events if event["type"] == "content_block_start"
                 and event["content_block"]["type"] == "tool_use"]
        assert calls == ([identifier] if not attempts else [])

        attempt = _direct_attempt(manage, account_id, request_id)
        if debug_capture:
            path = f'request-diagnostics/{request_id}/captures/{attempt["attempt_id"]}'
            snap = fixture.wait_for(lambda: manage("GET", path).get("snapshot"))
            assert snap["attempt_id"] == attempt["attempt_id"] and snap["account_id"] == account_id
            assert snap["stage"] == "tui_ingress" and snap["body"] == "" and "wire_final" not in snap
            assert snap["ingress"]["original_body_bytes"] > 0
            actions = {entry["name"]: entry for entry in snap["header_policy"]["decisions"]}
            assert actions["x-api-key"]["action"] == "drop" and actions["anthropic-beta"]["reason"]
            assert snap["stages"][-1]["stage"] == "wire_final" and snap["stages"][-1]["status"] == "unsupported"
        attempts.append({"request_id": request_id, "reservation_id": attempt["attempt_id"],
                         "outer_tools": len(incoming["tools"]), "model_tools": len(actual["tools"]),
                         "system_rows": len(system_rows), "model_tls": tls, "model_betas": betas,
                         "automatic_cache_ttls": automatic_ttls,
                         "safeguards": bool(actual.get("safeguards")),
                         "tool_use": calls, "model_posts": 1, "model_sha256": digest})
    assert _tool_blocks(received[1][1], "tool_result")[0]["tool_use_id"] == identifier
    assert len({row["reservation_id"] for row in attempts}) == 2
    report = {"attempts": attempts, "actual_local_executions": 1, "receipt_id": identifier,
              "plain_text_invocations": 1, "fixture_reply": final, "cache_ttl": cache_ttl}
    if bash:
        report.update(setting_during_receipt=changed, ordinary_api=_check_ordinary_cache(
            manage, token, received, deliveries, cache_ttl, final,
        ))
    return report


def _agent_round(body):
    texts = list(_user_texts(body))
    if CHILD_QUESTION in texts and AGENT_QUESTION not in texts:
        return "child"
    return "parent_receipt" if _tool_blocks(body, "tool_result") else "parent"


def agent_cache_reply(body, homes, final):
    """按父轮、子轮和原父回执生成隔离模型回复。
    @param body 实收正文。@param homes 客户端工作区。@param final 固定结尾。@return 合成 SSE。
    """
    phase = _agent_round(body)
    if phase == "parent":
        assert "Agent" in {tool["name"] for tool in body["tools"]}
        return fixture.message_sse({"type": "tool_use", "id": AGENT_ID, "name": "Agent", "input": {
            "subagent_type": AGENT_NAME, "description": "核对固定说明", "prompt": CHILD_QUESTION,
            "run_in_background": False,
        }}, "tool_use", "msg_ttl_parent_agent")
    text = "子代理已确认合成说明。" if phase == "child" else final
    return fixture.message_sse({"type": "text", "text": text}, "end_turn", "msg_ttl_" + phase)


def check_agent_cache(manage, token, account_id, received, homes, final, deliveries, *, cache_ttl):
    """一次保存两个时长，通过真实外层 CLI 检查主轮、子轮和原父回执。
    @param manage 管理入口。@param token 合成令牌。@param account_id 原账号。
    @param received TLS 实收。@param homes 客户工作区。@param final 预期结尾。
    @param deliveries 实收连接证据。@param cache_ttl 父轮设置。@return 逐轮观察结果。
    """
    requests = []
    (home,) = homes
    home.mkdir(mode=0o700)
    agent_settings = {AGENT_NAME: {"description": "合成缓存验收助手", "prompt": "只核对合成说明。",
                                   "tools": [], "model": "inherit"}}
    child_ttl = {"off": "off", "5m": "1h", "1h": "5m"}[cache_ttl]
    pair = {"cache_control_ttl_rewrite": cache_ttl, "subagent_cache_control_ttl_rewrite": child_ttl}
    manage("PUT", "settings", {**pair, "message_cache_control_rewrite": "off"})
    before = manage("GET", "settings")
    assert {key: before[key] for key in pair} == pair
    agent_headers = []

    def observe_agent_header(body, headers):
        # 只统计真实外层 CLI 自行发送的标识。测试期间不发设置写请求。
        phase = _agent_round(body)
        values = headers.get_all("x-claude-code-agent-id", [])
        assert len(values) == (phase == "child") and all(values)
        agent_headers.append(bool(values))

    command = [CLI, "--print", "--model", fixture.MODEL, "--no-session-persistence", "--permission-mode", "dontAsk",
               "--agents", json.dumps(agent_settings, ensure_ascii=False), "--allowedTools", f"Agent({AGENT_NAME})",
               "--output-format", "stream-json", "--verbose", "--include-partial-messages", "--", AGENT_QUESTION]
    with ExitStack() as stack:
        observer = _observe_ingress(stack, requests, before_send=observe_agent_header)
        result = run(command, cwd=home, env=_stock_environment(home, token, observer), capture_output=True,
                     text=True, timeout=55)
    assert result.returncode == 0 and len(received) == len(requests) == 3, (
        result.returncode, [(item[2], item[3]) for item in requests], len(received), result.stderr,
    )
    after = manage("GET", "settings")
    assert {key: after[key] for key in pair} == pair
    (completion,) = (event for line in result.stdout.splitlines()
                     if (event := json.loads(line)).get("type") == "result")
    assert completion["result"] == final and completion["subagent_stats"]["completed"] == 1
    attempts = []
    for (incoming, _, status, request_id, _, public), (digest, actual, _), has_header in zip(
            requests, received, agent_headers, strict=True):
        assert status == 200 and request_id and deliveries[digest]
        phase = _agent_round(incoming)
        ttl = child_ttl if phase == "child" else cache_ttl
        effective_ttl = direct_run_ttl(incoming, ttl)
        effective = model_body(incoming, {"ttl": effective_ttl, "sub2api": False, "adaptive": False},
                               native=True, client_marks=True)
        assert fixture.same_json_value(actual["messages"], effective["messages"])
        assert fixture.same_json_value(actual["tools"], effective["tools"])
        assert fixture.same_json_value(actual["thinking"], effective["thinking"])
        markers = _assert_automatic_cache(actual, effective_ttl)
        if "1h" in markers:
            assert "extended-cache-ttl-2025-04-11" in deliveries[digest]["betas"]
        tool_ids = [event["content_block"]["id"] for _, event in wire_events(BytesIO(public))
                    if event and event["type"] == "content_block_start" and event["content_block"]["type"] == "tool_use"]
        assert tool_ids == ([AGENT_ID] if phase == "parent" else [])
        attempt = _direct_attempt(manage, account_id, request_id)
        origin = attempt["context"]["tui_session_origin"]
        assert origin == ("live_process" if phase == "parent_receipt" else "new_session")
        attempts.append({"phase": phase, "cache_ttl": ttl, "automatic_cache_ttls": markers, "request_id": request_id,
                         "reservation_id": attempt["attempt_id"], "model_posts": 1, "session_origin": origin,
                         "outer_agent_header": has_header})
    assert [row["phase"] for row in attempts] == ["parent", "child", "parent_receipt"]
    (receipt,) = _tool_blocks(received[-1][1], "tool_result")
    assert receipt["tool_use_id"] == AGENT_ID and not receipt.get("is_error")
    return {"attempts": attempts, "receipt_id": AGENT_ID, "settings_saved_before_turn": pair,
            "settings_saves": 1}


class InterruptedAgentTool:
    """在原生闭合和公开交付之间复现子代理工具的中断。"""

    def __init__(self, boundary="partial", cli_version="2.1.293", interruptions=1):
        """等待公开端实际读取参数再注入故障。@param boundary 中断边界。
        @param cli_version 账号内部固定版本。@param interruptions 连续截断次数。@return 无。
        """
        self.boundary = boundary
        self.cli_version = cli_version
        self.prefix = Event()
        self.cut = False
        self.interruptions = interruptions
        self.cut_count = 0
        self.live_prefix = Event()
        self.live_replayed = Event()
        self.replacement_received = Event()
        self.competing_sent = Event()
        self.restart_sender = None

    @staticmethod
    def prepare(wire):
        """保持原响应头声明的长度。@param wire 合成模型完整响应。@return 原样响应。"""
        return wire

    def write(self, handler, wire):
        """只截断已选中的模型响应。@param handler 隔离 HTTPS 连接。@param wire 原声明响应。@return 无。"""
        if INTERRUPTED_TOOL_ID.encode() in wire:
            frames = list(wire_events(BytesIO(wire)))
            stop = next(index for index, (_, event) in enumerate(frames) if event["type"] == "content_block_stop")
            prefix = frames[:stop + 1] if self.boundary == "native-closed" else frames[:3]
            handler.wfile.write(b"".join(raw for raw, _ in prefix))
            handler.wfile.flush()
            assert self.prefix.wait(30), "公开客户端没有看到半段工具参数"
            self.cut = True
            self.cut_count += 1
            if self.boundary == "timeout":
                # 模型连接保持打开，沿原生 Mod 和发送器各自既有的等待预算收口。
                sleep(125)
            handler.close_connection = True
            fixture.startup_event("stock_child_tool_stream_cut", public_prefix=True, boundary=self.boundary)
        elif b'"msg_ttl_child"' in wire:
            first, start, delta, tail = wire.split(b"\n\n", 3)
            handler.wfile.write(b"\n\n".join((first, start, delta)) + b"\n\n")
            handler.wfile.flush()
            assert self.live_replayed.wait(20), "并发读者未接回子代理的同一回复"
            handler.wfile.write(tail)
            handler.wfile.flush()
        else:
            if fixture.RECONNECT_ID.encode() in wire:
                self.replacement_received.set()
                assert self.competing_sent.wait(20), "原样重试未与替代生成并发"
            handler.wfile.write(wire)
            handler.wfile.flush()

    def reply(self, body, homes, final):
        """生成父轮、子工具、替代轮和结尾。@param body 模型实收。@param homes 客户端目录。
        @param final 预定父轮结尾。@return 合成 SSE。
        """
        if _agent_round(body) != "child":
            return agent_cache_reply(body, homes, final)
        assert "Bash" in {tool["name"] for tool in body["tools"]}
        receipts = {block["tool_use_id"] for block in _tool_blocks(body, "tool_result")}
        assert INTERRUPTED_TOOL_ID not in receipts
        if fixture.RECONNECT_ID in receipts:
            return agent_cache_reply(body, homes, final)
        identifier = BASH_ID if BASH_ID not in receipts else (
            fixture.RECONNECT_ID if self.cut_count >= self.interruptions else
            INTERRUPTED_TOOL_ID + ("_" + str(self.cut_count) if self.cut_count else "")
        )
        (home,) = homes
        command = join([executable, str(home / "fixture-bash.py"), identifier])
        block = {"type": "tool_use", "id": identifier, "name": "Bash", "input": {"command": command}}
        wire = fixture.message_sse(block, "tool_use", "msg_" + identifier)
        if not identifier.startswith(INTERRUPTED_TOOL_ID):
            return wire
        events = [event for _, event in wire_events(BytesIO(wire))]
        events[0]["message"]["usage"]["input_tokens"] = fixture.INTERRUPTED_USAGE[0]
        argument = events[2]["delta"]["partial_json"]
        head = {**events[2], "delta": {"type": "input_json_delta", "partial_json": '{"command":'}}
        events[2]["delta"]["partial_json"] = argument[len('{"command":'):]
        return b"".join(map(fixture.frame, [*events[:2], head, *events[2:]]))

    def check(self, manage, token, account_id, received, homes, final, deliveries):
        """验证真实子代理回传两次工具结果并完成。@param manage 管理入口。@param token 合成公开令牌。
        @param account_id 原绑定账号。@param received 模型实收。@param homes 客户端目录。
        @param final 预定父轮结尾。@param deliveries 对端连接证据。@return 逐笔回执及尝试。
        """
        requests = []
        agent_ids = set()
        (home,) = homes
        home.mkdir(mode=0o700)
        (home / "fixture-bash.py").write_text(
            "from pathlib import Path\nimport sys\n"
            f"Path(__file__).with_name(sys.argv[1] + '.called').touch(exist_ok=False)\nprint({NOTE!r})\n"
        )
        settings = _tool_hook_settings(home, ("Bash",))
        agents = {AGENT_NAME: {"description": "合成中断验收助手", "prompt": "核对固定工具结果。",
                               "tools": ["Bash"], "model": "inherit"}}
        assert manage("PUT", f"accounts/{account_id}", {"tui_cli_version": self.cli_version})["tui_cli_version"] == self.cli_version

        def read_live_reply(body, headers):
            assert self.live_prefix.wait(20)
            with closing(HTTPConnection("127.0.0.1", 18090, timeout=20)) as connection:
                connection.request("POST", "/v1/messages", fixture.encoded(body), headers)
                with closing(connection.getresponse()) as response:
                    assert response.status == 200
                    prefix = fixture.read_tool_stream_data_lines(response, 3)
                    self.live_replayed.set()
                    sleep(fixture.SLOW_READER_PAUSE_SECONDS)
                    remaining = [line for line in response.read().splitlines(keepends=True) if line.startswith(b"data:")]
                    return response.getheader("x-cc2api-request-id"), prefix + remaining

        def try_original_receipt(body, headers):
            assert self.replacement_received.wait(20)
            with closing(HTTPConnection("127.0.0.1", 18090, timeout=20)) as connection:
                connection.request("POST", "/v1/messages", fixture.encoded(body), headers)
                self.competing_sent.set()
                with closing(connection.getresponse()) as response:
                    return response.status, response.getheader("x-cc2api-request-id"), response.read()

        def partial_checkpoint():
            with closing(connect("file:/native/tui-reconnect/receipts.db?mode=ro", uri=True)) as db:
                return db.execute("SELECT 1 FROM interrupted_tool_receipts i JOIN receipts r "
                                  "ON r.actor=i.actor AND r.revision=i.revision "
                                  "WHERE r.state='tool_started' AND i.native_limit='128000'").fetchone()

        def observe_agent(body, headers):
            nonlocal original, competing, replay
            if _agent_round(body) == "child":
                (agent,) = headers.get_all("x-claude-code-agent-id", [])
                agent_ids.add(agent)
                results = {block["tool_use_id"] for block in _tool_blocks(body, "tool_result")}
                forwarded = {key: value for key, value in headers.items()
                             if key.lower() not in ("content-length", "content-encoding")}
                if results == {BASH_ID}:
                    if original is None:
                        original = (body, forwarded)
                    elif competing is None:
                        # 原版客户端可原样重试 SSE，也可降低上限回退 JSON。两条路径都核对同一恢复许可。
                        if self.restart_sender is not None:
                            fixture.wait_for(partial_checkpoint)
                            self.restart_sender()
                        competing = pool.submit(try_original_receipt, *original)
                elif fixture.RECONNECT_ID in results:
                    assert replay is None
                    replay = pool.submit(read_live_reply, body, forwarded)

        def observe_prefix(event):
            if event.get("delta", {}).get("partial_json") == '{"command":':
                self.prefix.set()
            if event.get("delta", {}).get("text") == "子代理已确认合成说明。":
                self.live_prefix.set()

        command = [CLI, "--print", "--model", fixture.MODEL, "--no-session-persistence", "--permission-mode", "dontAsk",
                   "--agents", json.dumps(agents, ensure_ascii=False), "--allowedTools", f"Agent({AGENT_NAME})", "Bash",
                   "--settings", str(settings), "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                   "--", AGENT_QUESTION]
        original = competing = replay = None
        with ExitStack() as stack:
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
            observer = _observe_ingress(stack, requests, before_send=observe_agent, on_event=observe_prefix)
            environment = {**_stock_environment(home, token, observer), "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "128000"}
            result = run(command, cwd=home, env=environment, capture_output=True, text=True, timeout=165)
        assert result.returncode == 0 and self.cut_count == self.interruptions and len(received) == 5 + self.interruptions and len(agent_ids) == 1, (
            result.returncode, len(received), [(row[2], row[3]) for row in requests], result.stderr,
        )
        (completion,) = [event for line in result.stdout.splitlines() if (event := json.loads(line)).get("type") == "result"]
        assert completion["result"] == final and completion["subagent_stats"]["completed"] == 1
        callbacks = [json.loads(line)["tool_use_id"] for line in (home / "tool-execution.jsonl").read_text().splitlines()]
        assert callbacks == [BASH_ID, fixture.RECONNECT_ID]
        assert sorted(path.stem for path in home.glob("*.called")) == sorted(callbacks)
        child_models = [model for _, model, _ in received if _agent_round(model) == "child"]
        assert [[block["tool_use_id"] for block in _tool_blocks(model, "tool_result")] for model in child_models] == [
            [], *[[BASH_ID] for _ in range(self.interruptions + 1)], [BASH_ID, fixture.RECONNECT_ID],
        ]
        attempts = []
        bodies = []
        for body, _, status, request_id, _, public in requests:
            details = fixture.wait_for(lambda: _finished_request(manage, request_id))
            if not details["attempts"]:
                continue
            (attempt,) = details["attempts"]
            assert attempt["account_id"] == account_id and attempt["context"]["kernel_version"] == self.cli_version
            bodies.append(body)
            attempts.append({"request_id": request_id, "phase": _agent_round(body), "stream": body.get("stream"),
                             "max_tokens": body["max_tokens"], "status": status, "outcome": details["request"]["outcome"],
                             "retry_reason": attempt.get("retry_reason"), "error_event": b"event: error" in public})
        assert len(attempts) == len(received) == len(deliveries)
        assert attempts[2]["outcome"] == "body_error" and attempts[2]["error_event"], attempts[2]
        recovered = 2 + self.interruptions
        for attempt in attempts[3:recovered]:
            assert attempt["retry_reason"] == "tui_reconnect_regenerated" and attempt["outcome"] in ('body_error','upstream_rejected','transport_error'), attempt
        assert attempts[recovered]["retry_reason"] == "tui_reconnect_regenerated" and attempts[recovered]["outcome"] == "success", attempts[recovered]
        assert bodies[2]["stream"] is True and bodies[2]["max_tokens"] == 128000
        same_representation = bodies[3] == bodies[2]
        assert same_representation or bodies[3] == {**bodies[2], "stream": False, "max_tokens": 64000}
        assert received[3][1]["max_tokens"] == attempts[3]["max_tokens"] == bodies[3]["max_tokens"]
        assert replay is not None
        replay_id, replay_frames = replay.result()
        live_reply, = [row[5] for row in requests if row[3] == attempts[recovered + 1]["request_id"]]
        assert replay_frames == [line for line in live_reply.splitlines(keepends=True) if line.startswith(b"data:")]
        reused = fixture.wait_for(lambda: _finished_request(manage, replay_id))
        assert reused["request"]["outcome"] == "tui_reconnect_stream" and not reused["attempts"], reused
        assert competing is not None
        competing_status, competing_id, competing_wire = competing.result()
        competing_detail = fixture.wait_for(lambda: _finished_request(manage, competing_id))
        assert not competing_detail["attempts"], competing_detail
        if same_representation:
            assert competing_status == 200 and competing_detail["request"]["outcome"] == "tui_reconnect_stream", competing_detail
            replacement, = [row[5] for row in requests if row[3] == attempts[3]["request_id"]]
            assert [line for line in competing_wire.splitlines() if line.startswith(b"data:")] == [
                line for line in replacement.splitlines() if line.startswith(b"data:")]
        else:
            assert competing_status in (400, 409), competing_detail

        def usage_records():
            with closing(connect(home.parent / "gateway.db")) as db:
                rows = db.execute("SELECT input_tokens,output_tokens,partial FROM usage_records "
                                  "WHERE account_id=? ORDER BY started_at", (account_id,)).fetchall()
            return rows if len(rows) >= len(attempts) else None

        usage = fixture.wait_for(usage_records)
        assert [row[2] for row in usage] == [0, 0, *([1] * self.interruptions), 0, 0, 0], usage
        return {"attempts": attempts, "client_tool_calls": callbacks, "child_completed": True, "usage": usage,
                "live_replay_request_id": replay_id, "live_replay_new_attempts": 0,
                "competing_retry_status": competing_status, "competing_retry_new_attempts": 0,
                "recovery_representation": "sse" if same_representation else "json",
                "sender_restarted": self.restart_sender is not None, "boundary": self.boundary,
                "inner_cli_version": self.cli_version, "interruptions":self.cut_count}

    def bind_restart(self, restart):
        """接入隔离发送器的重启入口。@param restart 以同账号卷启动新发送器。@return 无。"""
        self.restart_sender = restart


def _finished_request(manage, request_id):
    detail = manage("GET", f"request-diagnostics/{request_id}")
    return detail if detail["request"].get("finished_at") else None


class InterruptedAgentModel(core.ObservedModel):
    """给隔离模型的一次响应分配可供真实进程旁读的回执。"""

    def send_response(self, code, message=None):
        """为本次模型响应写入关联 ID。@param code 状态。@param message 状态说明。@return 无。"""
        super().send_response(code, message)
        self.send_header("request-id", "req_" + uuid4().hex)


def main():
    """以镜像已安装组件运行一次外部客户端验收。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("text", *STOCK_TOOLS, "error", "default-opus", "ttl-bash", "ttl-agent",
                                          "interrupted-agent-tool"),
                        required=True)
    parser.add_argument("--cache-ttl", choices=("off", "5m", "1h"), default="1h")
    parser.add_argument("--debug-capture", action="store_true", help="用 Debug 与账号内容采集配置验证真实直发")
    parser.add_argument("--restart-sender-on-recovery", action="store_true", help="在子代理的非流式回退前重启隔离发送器")
    parser.add_argument("--tool-stream-boundary", choices=("partial", "native-closed", "timeout"), default="partial",
                        help="工具半段参数、原生已闭合或保持连接后等待原生超时")
    parser.add_argument("--interruptions", type=int, choices=(1, 2), default=1,
                        help="真实子代理验收连续一次或两次断流")
    parser.add_argument("--inner-cli-version", choices=tuple(core.PROGRAMS), default="2.1.293",
                        help="工具断流场景中账号实际运行的固定 CLI")
    parser.add_argument("--gateway", type=Path, default=Path("/verification/claude-code-gateway"))
    parser.add_argument("--sender", type=Path, default=Path("/usr/local/bin/account-sender"))
    args = parser.parse_args()
    if args.restart_sender_on_recovery and args.case != "interrupted-agent-tool":
        parser.error("--restart-sender-on-recovery 需要 --case interrupted-agent-tool")
    assert Path("/.dockerenv").is_file() and {name for _, name in if_nameindex()} == {"lo"}
    managed = args.case in ("default-opus", "ttl-bash", "ttl-agent", "interrupted-agent-tool")
    files = [Path("/opt/flower/tui") / name for name in (
        "tui_source.py", "tui_sender_launch.py", "tui_session.py", "tui-guard", "tui-mod/hooks/session.js",
    )]
    if managed:
        module_path.append(str(fixture.ROOT / "services/orchestrator"))
        files.extend(Path("/opt/flower/tui") / name for name in ("tui_cold_history.py", "tui_direct.py",
                                                                  "tui-direct-mod/hooks/engine.js"))
    else:
        files.extend([Path("/opt/flower/tui/frozen_tui_source.py"), Path("/etc/claude-code/managed-settings.json"),
                      Path(f"/opt/{core.POLICY_MARKET}/{core.POLICY_PLUGIN}/hooks/observe.js")])

    def digests():
        return {str(path): sha256(path.read_bytes()).hexdigest() for path in files}

    before = digests()
    versions = {}
    for version, expected in core.PROGRAMS.items():
        executable = Path(f"/cli/{version}/node_modules/.bin/claude")
        with executable.open("rb") as file:
            assert file_digest(file, "sha256").hexdigest() == expected
        versions[version] = run([executable, "--version"], check=True, stdout=PIPE, text=True, timeout=5).stdout.strip()
        assert versions[version].split()[0] == version
    measure = None if managed else ModelTimes(mixed=args.case in MIXED_CASES)
    model_handler = core.ObservedModel
    if args.case == "ttl-agent":
        reply, check_client = agent_cache_reply, partial(check_agent_cache, cache_ttl=args.cache_ttl)
    elif args.case == "interrupted-agent-tool":
        measure = InterruptedAgentTool(args.tool_stream_boundary, args.inner_cli_version, args.interruptions)
        reply, check_client, model_handler = measure.reply, measure.check, InterruptedAgentModel
    elif managed:
        bash = args.case == "ttl-bash"
        reply = partial(default_opus_reply, bash=bash)
        check_client = partial(check_default_opus, cache_ttl=args.cache_ttl, bash=bash, debug_capture=args.debug_capture)
    else:
        reply = partial(model_reply, case=args.case)
        check_client = partial(check, case=args.case, model_times=measure)
    observe = observe_stock_proxy if managed else observe_delivery
    with patch.multiple(fixture, STOCK_POLICIES=("append",), observe_stock_delivery=observe,
                        QuietHandler=model_handler, stock_model_reply=reply,
                        verify_stock_client=check_client), TemporaryDirectory() as folder:
        report = fixture.verify(args.gateway, args.sender, Path(folder), installed_runtime=True, stock_client=True,
                                trace_startup=True, failure_boundaries=True, model_stream_probe=measure,
                                history_cache_ttl=args.cache_ttl if managed and args.case != "ttl-agent" else None,
                                stock_managed_policy=install_stock_policy if managed else None,
                                stock_content_capture=args.debug_capture,
                                bind_stock_restart=measure.bind_restart if args.restart_sender_on_recovery else None)
    assert digests() == before
    print(json.dumps({**report, "cli_versions": versions, "installed_file_sha256": before},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
