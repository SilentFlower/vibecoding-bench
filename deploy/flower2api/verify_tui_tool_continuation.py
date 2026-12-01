"""在断网容器验证真实 CLI 的大历史图片续轮及旧窗口恢复。"""

from argparse import ArgumentParser
from contextlib import ExitStack
from functools import partial
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from random import Random
from socket import if_nameindex
from sqlite3 import connect
from struct import pack
from subprocess import PIPE, run
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zlib import compress, crc32

import verify_tui_cold_history as fixture
import verify_tui_installed_direct_stock as stock
from fixtures.native_model_send.stock_messages import _tool_blocks
from tui_cache_policy import direct_run_ttl, model_body
from tui_messages import wire_events


def image_png():
    """生成能触发原版尺寸说明的合成 PNG。@return 图片字节。"""
    def chunk(kind, value):
        return pack("!I", len(value)) + kind + value + pack("!I", crc32(kind + value))

    width, height = 2560, 1271
    random = Random(7)
    pixels = b"".join(b"\0" + random.randbytes(width * 3) for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", compress(pixels)) + chunk(b"IEND", b""))


def model_reply(body, homes, final):
    """返回一次 Read 或完成答复，并提供合成缓存用量。@param body 模型实收。
    @param homes 合成客户端工作区。@param final 完成文字。@return SSE 字节。
    """
    returned = bool(_tool_blocks(body, "tool_result"))
    block = ({"type": "text", "text": final} if returned else
             {"type": "tool_use", "id": "toolu_fixture_image", "name": "Read",
              "input": {"file_path": str(homes[0] / "fixture-image.png")}})
    wire = fixture.message_sse(block, "end_turn" if returned else "tool_use", "msg_fixture_image")
    events = [event for _, event in wire_events(BytesIO(wire))]
    events[0]["message"]["usage"].update(cache_creation_input_tokens=0 if returned else 128,
                                         cache_read_input_tokens=128 if returned else 0)
    return b"".join(map(fixture.frame, events))


def check(manage, token, account_id, received, homes, final, deliveries, *, version, cache_ttl, temporary, fail_first_large):
    """核对原进程续接、完整大回调、缓存前缀和存量失败分支。
    @param manage 合成管理 API。@param token 合成公开令牌。@param account_id 被测账号。
    @param received 实收模型请求。@param homes 客户端工作区。@param final 期望答复。
    @param deliveries 模型连接证据。@param version 固定 CLI 版本。@param cache_ttl 缓存策略。
    @param temporary 隔离数据库目录。@param fail_first_large 是否注入一次许可前故障。@return 受控验证摘要。
    """
    manage("PUT", f"accounts/{account_id}", {"client_system_prompt_policy": "replace", "tui_cli_version": version})
    manage("PUT", "settings", {"cache_control_ttl_rewrite": cache_ttl,
                               "allowed_claude_code_versions": "2.1.89-2.1.321"})
    home = homes[0]
    home.mkdir(mode=0o700)
    (home / "fixture-image.png").write_bytes(image_png())
    cli = Path(f"/cli/{version}/node_modules/.bin/claude")
    settings = stock._tool_hook_settings(home, ("Read",))
    requests = []
    prompt = "请读取当前目录 fixture-image.png 并回答。"
    with ExitStack() as stack:
        observer = stock._observe_ingress(stack, requests)
        result = run([cli, "--print", "--model", fixture.MODEL, "--no-session-persistence",
                      "--tools", "Read", "--allowedTools", "Read", "--permission-mode", "dontAsk",
                      "--settings", str(settings),
                      "--output-format", "stream-json", "--verbose", "--system-prompt", "读取合成图片并回答。"],
                     input=prompt, cwd=home, env=stock._stock_environment(home, token, observer),
                     stdout=PIPE, stderr=PIPE, text=True, timeout=90)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    (done,) = [event for event in events if event.get("type") == "result"]
    assert result.returncode == 0 and not done["is_error"], (result.returncode, done.get("result", "")[:200])
    assert len(requests) == len(received) == 2, (len(requests), len(received))
    assert all(row[2] == 200 for row in requests)
    follow = requests[-1][0]
    actual = received[-1][1]
    assert _tool_blocks(actual, "tool_result") == _tool_blocks(follow, "tool_result")
    assert any(block["type"] == "image" for result in _tool_blocks(follow, "tool_result")
               for block in result["content"])
    caption = [block for block in follow["messages"][-1]["content"] if block["type"] == "text"]
    assert any(block["text"].startswith("[Image:") for block in caption)
    def content_only(value):
        if isinstance(value, dict):
            return {key: content_only(item) for key, item in value.items() if key != "cache_control"}
        if isinstance(value, list):
            return [content_only(item) for item in value]
        return value

    # 官方 CLI 会随新轮移动缓存断点，稳定业务前缀和当前断点分别核对。
    assert content_only(received[0][1]["messages"]) == content_only(actual["messages"][:-2])
    effective_ttl = direct_run_ttl(requests[0][0], cache_ttl)
    expected = model_body(follow, {"sub2api": False, "adaptive": False, "ttl": effective_ttl},
                          native=True, client_marks=True)
    assert actual["messages"] == expected["messages"]
    attempt = stock._direct_attempt(manage, account_id, requests[-1][3])
    assert attempt["context"]["tui_session_origin"] == "live_process", attempt["context"]
    tools = [block for event in events if event.get("type") == "assistant"
             for block in event["message"]["content"] if block["type"] == "tool_use"]
    assert [block["id"] for block in tools] == ["toolu_fixture_image"]
    executed = [json.loads(line) for line in (home / "tool-execution.jsonl").read_text().splitlines()]
    assert [row["tool_use_id"] for row in executed] == ["toolu_fixture_image"]
    session = json.loads(follow["metadata"]["user_id"])["session_id"]
    # 重建现场旧轮形状：原组已退出，旧分叉仍保留未知投递认领。
    with connect(temporary / "gateway.db") as database:
        row = database.execute("SELECT id,principal_id,binding,tools FROM tui_native_turns WHERE session_id=? AND tools LIKE '#%' LIMIT 1",
                               (session,)).fetchone()
        assert row is not None
        database.execute("UPDATE tui_native_turns SET version='tui-v2:orphan:waiting' WHERE id=?", (row[0],))
        database.execute("INSERT INTO tui_native_turns VALUES(?,?,?,?,?,?,?)",
                         ("fixture-old-failed-fork", account_id, row[1], session, row[2], "tui-v2:2.1.293:1",
                          "!fork:" + sha256(b"older-failed-input").hexdigest()))
    continued = {**follow, "messages": [*follow["messages"], {"role": "user", "content": "继续"}]}
    status, wire = fixture.call(18090, "POST", "/v1/messages", token, continued,
                                {"User-Agent": f"claude-cli/{version} (external, cli)",
                                 "x-claude-code-session-id": session})
    assert status == 200 and final.encode() in wire, (status, wire[:200])
    assert len(received) == 3
    assert _tool_blocks(received[-1][1], "tool_result") == _tool_blocks(follow, "tool_result")
    assert received[-1][1]["messages"][-1]["content"] == "继续"
    image = next(block for result in _tool_blocks(follow, "tool_result")
                 for block in result["content"] if block["type"] == "image")
    large = {**follow, "messages": [{"role": "user", "content": [image] * 7},
                                    {"role": "assistant", "content": "这些是合成的历史附件。"},
                                    *continued["messages"]]}
    assert len(fixture.encoded(large)) > 4 * 1024 * 1024
    with connect(temporary / "gateway.db") as database:
        prior_pending = set(database.execute("SELECT id FROM tui_native_turns WHERE session_id=? AND tools LIKE '!fork:%'",
                                             (session,)))
    status, wire = fixture.call(18090, "POST", "/v1/messages", token, large,
                                {"User-Agent": f"claude-cli/{version} (external, cli)",
                                 "x-claude-code-session-id": session})
    if fail_first_large:
        assert status == 503 and len(received) == 3, (status, len(received), wire[:200])
        with connect(temporary / "gateway.db") as database:
            remaining = set(database.execute("SELECT id FROM tui_native_turns WHERE session_id=? AND tools LIKE '!fork:%'",
                                            (session,)))
            assert remaining <= prior_pending, (prior_pending, remaining)
        status, wire = fixture.call(18090, "POST", "/v1/messages", token, large,
                                    {"User-Agent": f"claude-cli/{version} (external, cli)",
                                     "x-claude-code-session-id": session})
    assert status == 200 and final.encode() in wire, (status, wire[:200])
    assert len(received) == 4
    assert _tool_blocks(received[-1][1], "tool_result") == _tool_blocks(follow, "tool_result")
    return {"cli_version": version, "cache_ttl": cache_ttl, "history_bytes": len(fixture.encoded(large)),
            "effective_cache_ttl": effective_ttl,
            "before_model_retries": int(fail_first_large),
            "client_tool_executions": len(executed), "model_posts": len(received),
            "receipt_origin": attempt["context"]["tui_session_origin"], "old_window_status": status,
            "stable_message_prefix": True, "synthetic_usage": done["usage"],
            "model_body_sha256": [digest for digest, _, _ in received]}


def parallel_reply(body, homes, final):
    """为普通 API 返回并行组或完整答复。@param body 模型正文。@param homes 合成工作区。
    @param final 完成文字。@return 同次模型 SSE。
    """
    if _tool_blocks(body, "tool_result"):
        return fixture.message_sse({"type": "text", "text": final}, "end_turn", "msg_parallel_done")
    return stock.mixed_model_reply([{"type": "tool_use", "id": "toolu_parallel_" + name,
                                     "name": body["tools"][0]["name"], "input": {"file_path": name}}
                                    for name in ("a", "b")])


def check_parallel(manage, token, account_id, received, homes, final, deliveries, *, restart):
    """用真实内层 CLI 核对并行图文回执、发送器重启及原回复重读。
    @param manage 合成管理 API。@param token 合成令牌。@param account_id 被测账号。
    @param received 模型实收。@param homes 合成工作区。@param final 完成文字。
    @param deliveries 模型连接证据。@param restart 已绑定的隔离发送器重启函数。@return 验证摘要。
    """
    headers = {"User-Agent": "flower-tool-continuation-fixture/1", "x-session-id": str(uuid4())}
    body = {"model": fixture.MODEL, "max_tokens": 128, "stream": False,
            "tools": [{"name": "Read", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "并行读取合成附件。",
                                                       "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}]}
    status, wire = fixture.call(18090, "POST", "/v1/messages", token, body, headers)
    assert status == 200 and len(received) == 1, (status, wire[:200])
    offered = json.loads(wire)["content"]
    calls = [block for block in offered if block["type"] == "tool_use"]
    assert len(calls) == 2
    image = fixture.fixture_image_blocks(all_formats=False)[0]
    results = [{"type": "tool_result", "tool_use_id": call["id"],
                "content": [{"type": "text", "text": "合成结果 " + call["id"]}, image]} for call in reversed(calls)]
    extra = {"type": "text", "text": "请结合两项结果继续。", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
    follow = {**body, "messages": [*body["messages"], {"role": "assistant", "content": offered},
                                   {"role": "user", "content": [*results, extra]}]}
    partial = {**follow, "messages": [*follow["messages"][:-1], {"role": "user", "content": results[:1]}]}
    assert fixture.call(18090, "POST", "/v1/messages", token, partial, headers)[0] == 400
    assert len(received) == 1
    restart[0]()
    ids = []
    status, wire = fixture.call(18090, "POST", "/v1/messages", token, follow, headers,
                                observe_headers=lambda response: ids.append(response.getheader("x-cc2api-request-id")))
    assert status == 200 and final.encode() in wire and len(received) == 2, (status, wire[:200], len(received))
    actual = received[-1][1]
    assert _tool_blocks(actual, "tool_result") == results
    assert actual["messages"][-1]["content"][-1] == extra
    assert received[0][1]["messages"] == actual["messages"][:-2]
    repeated, reply = fixture.call(18090, "POST", "/v1/messages", token, follow, headers)
    assert repeated == 200 and reply == wire and len(received) == 2
    attempt = stock._direct_attempt(manage, account_id, ids[0])
    return {"mode": "api_parallel_restart", "model_posts": len(received),
            "tool_ids": [call["id"] for call in calls], "synthetic_receipts": len(results),
            "receipt_origin": attempt["context"]["tui_session_origin"], "stable_message_prefix": True,
            "same_response_replayed": True}


def main():
    """装配断网真实组件并输出验收摘要。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--cli-version", choices=("2.1.293", "2.1.321"), required=True)
    parser.add_argument("--cache-ttl", choices=("off", "5m", "1h"), default="off")
    parser.add_argument("--fail-first-large", action="store_true")
    parser.add_argument("--api-parallel-restart", action="store_true")
    parser.add_argument("--gateway", type=Path, default=Path("/verification/claude-code-gateway"))
    parser.add_argument("--sender", type=Path, default=Path("/usr/local/bin/account-sender"))
    args = parser.parse_args()
    assert Path("/.dockerenv").is_file() and {name for _, name in if_nameindex()} == {"lo"}
    fixture.install_source()
    if args.fail_first_large:
        module = Path("/opt/flower/tui/tui_session.py")
        with module.open("a") as output:
            output.write('''
# 仅断网夹具安装一次许可前故障，正式源码保持原样。
_fixture_callback = _Actor.callback
_fixture_failed_large = False
def _fixture_callback_once(self, path, data):
    global _fixture_failed_large
    if path == "/begin" and not _fixture_failed_large and len(_json(self.claim.direct_options)) > 4 * 1024 * 1024:
        _fixture_failed_large = True
        raise RuntimeError("合成的模型许可前故障")
    return _fixture_callback(self, path, data)
_Actor.callback = _fixture_callback_once
''')
    with TemporaryDirectory(prefix="tool-continuation-") as directory:
        temporary = Path(directory)
        restart = []
        checker = (partial(check_parallel, restart=restart) if args.api_parallel_restart else
                   partial(check, version=args.cli_version, cache_ttl=args.cache_ttl,
                           temporary=temporary, fail_first_large=args.fail_first_large))
        with patch.multiple(fixture, QuietHandler=stock.core.ObservedModel,
                            observe_stock_delivery=stock.observe_stock_proxy,
                            stock_model_reply=parallel_reply if args.api_parallel_restart else model_reply,
                            verify_stock_client=checker):
            report = fixture.verify(args.gateway, args.sender, temporary, installed_runtime=True,
                                    stock_client=True, trace_startup=True, stock_managed_policy=stock.install_stock_policy,
                                    bind_stock_restart=restart.append if args.api_parallel_restart else None)
        print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
