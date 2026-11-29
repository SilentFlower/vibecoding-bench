"""在断网容器里，用官方 Claude Code 2.1.293 比较两种上游 400 的实际请求次数。"""

from argparse import ArgumentParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from socket import if_nameindex
from subprocess import run
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit


def measure(program, message):
    """只统计携带本轮问题的模型 POST。@param program 原版 CLI。@param message 上游错误说明。@return 实收摘要。"""
    prompt = "FLOWER_CLI_293_ERROR_PROBE"
    error_body = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}}).encode()
    peers = []

    class Model(BaseHTTPRequestHandler):
        """持续返回同一错误，支持 CLI 在同一连接再次发送。"""

        protocol_version = "HTTP/1.1"

        def do_POST(self):
            """读取整笔请求后记录连接。@return 无。"""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if urlsplit(self.path).path != "/v1/messages" or prompt not in json.dumps(body.get("messages", [])):
                self.send_error(404)
                return
            peers.append(self.client_address)
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error_body)))
            self.end_headers()
            self.wfile.write(error_body)

        def log_message(self, *args):
            """省略本机服务的访问日志。@param args 日志参数。@return 无。"""

    with TemporaryDirectory() as home, ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            env = {"HOME": home, "PATH": os.defpath, "TERM": "dumb", "CI": "1",
                   "CLAUDE_CONFIG_DIR": str(Path(home) / ".claude"),
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
                   "CLAUDE_CODE_MAX_RETRIES": "0", "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
                   "ANTHROPIC_API_KEY": "synthetic-local", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}"}
            cli = run([program, "-p", "--model", "claude-sonnet-4-6", "--tools", "", "--no-session-persistence",
                       "--output-format", "stream-json", "--verbose", "--include-partial-messages", prompt],
                      cwd=home, env=env, capture_output=True, text=True, timeout=35)
        finally:
            server.shutdown()
            thread.join()
    events = [json.loads(line) for line in cli.stdout.splitlines()]
    result, = (event for event in events if event["type"] == "result")
    assert cli.returncode != 0 and result["is_error"] and "400" in result["result"], result
    return {"http_posts": len(peers), "tcp_connections": len(set(peers))}


def main():
    """在只有回环网卡的容器中验证固定版本，输出两种错误的结果。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, default=Path("/cli/2.1.293/node_modules/.bin/claude"))
    program = parser.parse_args().cli.resolve(strict=True)
    assert Path("/.dockerenv").is_file() and {name for _, name in if_nameindex()} == {"lo"}
    version = run([program, "--version"], capture_output=True, text=True, check=True, timeout=10).stdout.split()[0]
    assert version == "2.1.293", version
    ordinary = measure(program, "controlled fixture")
    signature = measure(program, "messages.1.content.0: Invalid signature in thinking block")
    assert ordinary == {"http_posts": 3, "tcp_connections": 1}, ordinary
    assert signature == {"http_posts": 1, "tcp_connections": 1}, signature
    print(json.dumps({"cli": version, "generic_400": ordinary, "signature_400": signature}))


if __name__ == "__main__":
    main()
