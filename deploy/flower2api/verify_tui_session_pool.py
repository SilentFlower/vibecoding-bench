"""在断网账号容器中，用真实网关、发送器及官方 CLI 验收 V2 上游会话池。"""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import file_digest, sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from re import escape, search
from shlex import join
from socket import if_nameindex
from sqlite3 import connect
from subprocess import PIPE, run
from tempfile import TemporaryDirectory
from threading import Event, Lock, local
from time import sleep, time_ns
from unittest.mock import patch
from uuid import uuid4

import verify_tui_cold_history as fixture
import verify_tui_core_http_hook as core
import verify_tui_installed_direct_stock as stock
from fixtures.native_model_send.stock_messages import CLI, _tool_blocks, _user_texts
from verify_tui_final_tls import serve
from verify_tui_http_handoff import message_sse


class PoolProof:
    """维护合成聊天、实际模型收件与工具等待屏障。"""

    def __init__(self, directory: Path, version: str, restart: bool, uppercase: bool = False):
        """创建一次验收。@param directory 私有临时目录。@param version 内层版本。
        @param restart 是否在工具等待期间重启发送器。@param uppercase 是否使用大写入站 UUID。@return 无。
        """
        self.directory, self.version, self.restart = directory, version, restart
        self.nonce = uuid4().hex
        self.labels = ("warm0", "warm1", "warm2", "warm3", "A", "B", "warm4", "warm5")
        self.homes = {label: directory / label for label in self.labels}
        self.sessions = {label: str(uuid4()) for label in self.labels}
        self.uppercase = uppercase
        if uppercase:
            self.sessions = {label: value.upper() for label, value in self.sessions.items()}
        self.received = []
        self.headers = []
        self.lock = Lock()
        self.current = local()
        self.arrived = {(label, phase): Event() for label in ("A", "B") for phase in ("root", "child")}
        self.release = {key: Event() for key in self.arrived}
        self.executions = []
        self.restart_sender = None

    def marker(self, label):
        """取得合成的聊天标记。@param label 聊天名称。@return 唯一标记。"""
        return f"pool_probe_{label}_{self.nonce}"

    def reply(self, body, _homes, _final):
        """根据各聊天自己的历史给出原生 Read、Agent 或结尾。
        @param body 实际模型收件。@param _homes 既有夹具参数。@param _final 既有夹具参数。
        @return 本轮合成模型 SSE。
        """
        texts = list(_user_texts(body))
        (label,) = [label for label in self.labels if any(self.marker(label) in value for value in texts)]
        upstream = json.loads(body["metadata"]["user_id"])["session_id"]
        assert search(r"\bcc_version=" + escape(self.version) + r"\b", body["system"][0]["text"]), "实际 CLI 版本与账号选择不符"
        self.current.upstream = upstream
        child = any("pool_child_" + label in value for value in texts)
        with self.lock:
            self.received.append({"label": label, "child": child, "upstream": upstream,
                                  "body": body})
        if label.startswith("warm") or any("pool_resume_" in value for value in texts):
            return message_sse({"type": "text", "text": self.marker(label) + "_done"}, "end_turn", "msg_pool_done")
        results = {block["tool_use_id"]: block for block in _tool_blocks(body, "tool_result")}
        name = "child" if child else "root"
        identifier = "toolu_pool_" + label + "_" + name
        if identifier not in results:
            block = {"type": "tool_use", "id": identifier, "name": "Read",
                     "input": {"file_path": str(self.homes[label] / (name + ".txt"))}}
            return message_sse(block, "tool_use", "msg_pool_read")
        expected = self.marker(label) + "_" + name + "_file"
        assert expected in json.dumps(results[identifier], ensure_ascii=False), (label, name, "回执归属错误")
        if not child and "toolu_pool_agent_" + label not in results:
            block = {"type": "tool_use", "id": "toolu_pool_agent_" + label, "name": "Agent", "input": {
                "subagent_type": "pool-worker", "description": "核对私有便签",
                "run_in_background": False,
                "prompt": self.marker(label) + " pool_child_" + label + " 请读取 child.txt 后返回便签内容。",
            }}
            return message_sse(block, "tool_use", "msg_pool_agent")
        if not child:
            assert self.marker(label) + "_child_file" in json.dumps(results["toolu_pool_agent_" + label], ensure_ascii=False), (
                label, results["toolu_pool_agent_" + label])
        return message_sse({"type": "text", "text": self.marker(label) + ("_child_file" if child else "_done")},
                           "end_turn", "msg_pool_final")

    def hook_handler(self):
        """构建只接收合成工具执行的回环服务。@return HTTP 处理器。"""
        proof = self

        class Hook(BaseHTTPRequestHandler):
            """真实外层 CLI 的 Read 开始屏障。"""

            def log_message(self, *_):
                """省略合成 HTTP 访问日志。@return 无。"""

            def do_POST(self):
                """记录原生工具身份并等待测试放行。@return 无。"""
                packet = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                label = self.path.strip("/")
                phase = Path(packet["tool_input"]["file_path"]).stem
                key = (label, phase)
                assert key in proof.arrived
                with proof.lock:
                    proof.executions.append((label, phase, packet.get("agent_id"), packet["tool_use_id"]))
                proof.arrived[key].set()
                assert proof.release[key].wait(60), (label, phase, "工具放行超时")
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        return Hook

    def observe_model(self):
        """从实际 HTTPS 收件头核对当前模型正文身份。@return 模型处理器。"""
        proof = self

        class Model(core.ObservedModel):
            """在原有模型夹具上核对实际会话头。"""

            def send_response(self, code, message=None):
                """记录同一个模型 POST 的请求头。@param code HTTP 状态。
                @param message 状态文字。@return 无。
                """
                header = self.headers.get("x-claude-code-session-id")
                expected = getattr(proof.current, "upstream", None)
                if self.command == "POST" and header is not None and expected is not None:
                    assert header == expected, "模型元数据和实际会话头不一致"
                    with proof.lock:
                        proof.headers.append(header)
                    del proof.current.upstream
                return super().send_response(code, message)

        return Model

    def bind_restart(self, restart):
        """接收原有夹具的受控重启入口。@param restart 保留账号卷重启。@return 无。"""
        self.restart_sender = restart

    def check(self, manage, token, account, received, _homes, _final, deliveries):
        """驱动八个真实聊天、共享 ID、跨 TTL 工具及子代理恢复。
        @param manage 管理入口。@param token 合成令牌。@param account 合成账号。
        @param received 原生模型收件。@param _homes 既有夹具参数。@param _final 既有夹具参数。
        @param deliveries 原生 socket 归属。@return 脱敏验证结果。
        """
        manage("PUT", f"accounts/{account}", {"upstream_session_pool_enabled": True,
            "upstream_session_pool_size": 4, "upstream_session_ttl_minutes": 5,
            "upstream_session_refresh_policy": "owner_only", "tui_cli_version": self.version})
        database = self.directory / "gateway.db"
        with ExitStack() as stack:
            hooks = serve(stack, ThreadingHTTPServer(("127.0.0.1", 0), self.hook_handler()))
            for label, home in self.homes.items():
                home.mkdir(mode=0o700)
                for phase in ("root", "child"):
                    (home / (phase + ".txt")).write_text(self.marker(label) + "_" + phase + "_file\n")
                hook = home / "hook.py"
                hook.write_text("import json,sys,urllib.request\n"
                    "data=sys.stdin.buffer.read()\n"
                    f"url='http://127.0.0.1:{hooks.server_port}/{label}'\n"
                    "with urllib.request.urlopen(urllib.request.Request(url,data=data),timeout=65) as r:r.read()\n")
                settings = {"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{
                    "type": "command", "command": join(["/usr/local/bin/python3", str(hook)]), "timeout": 70,
                }]}]}}
                (home / "settings.json").write_text(json.dumps(settings))
            requests = []
            observer = stock._observe_ingress(stack, requests)

            def cli(label, *, resume=False):
                home = self.homes[label]
                args = [CLI, "--print", "--model", "claude-opus-5-5", "--permission-mode", "dontAsk",
                        "--tools", "Read,Agent", "--allowedTools", "Read", "Agent(pool-worker)",
                        "--strict-mcp-config", "--setting-sources", "", "--settings", str(home / "settings.json"),
                        "--agents", json.dumps({"pool-worker": {"description": "隔离便签助手", "prompt": "读取当前目录的私有便签。",
                                                              "tools": ["Read"]}}),
                        "--resume" if resume else "--session-id", self.sessions[label],
                        "--", self.marker(label) + (" pool_resume_" + label if resume else " 请核对私有便签。")]
                environment = {**stock._stock_environment(home, token, observer), "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
                result = run(args, cwd=home, env=environment,
                             stdout=PIPE, stderr=PIPE, text=True, timeout=120)
                assert result.returncode == 0 and self.marker(label) + "_done" in result.stdout, (
                    label, result.returncode, result.stderr[-600:], result.stdout[-600:])
                return result.returncode

            for label in self.labels[:4]:
                cli(label)
            # 由现有稳定哈希构造两个确实映射到相同成员的新真实 Session。
            for label in ("A", "B"):
                while True:
                    candidate = str(uuid4())
                    if self.uppercase:
                        candidate = candidate.upper()
                    slot = (int.from_bytes(sha256(candidate.encode()).digest()[:4], "big") & 0x7fffffff) % 4
                    if slot == 0:
                        self.sessions[label] = candidate
                        break
            with ThreadPoolExecutor(max_workers=2) as workers:
                pending = {label: workers.submit(cli, label) for label in ("A", "B")}
                for phase in ("root", "child"):
                    for label in ("A", "B"):
                        assert self.arrived[(label, phase)].wait(50), (label, phase, "未进入真实工具等待")
                    # 使用正式持久池，成员策略时间接近五分钟窗口末端，再等待真实时间跨过 TTL。
                    cutoff = time_ns() // 1_000_000 - 300_000 + 2000
                    with closing(connect(database)) as connection:
                        with connection:
                            connection.execute("UPDATE tui_upstream_pool_members SET last_seen_ms=? WHERE account_id=?", (cutoff, account))
                    sleep(2.2)
                    if phase == "root" and self.restart:
                        assert self.restart_sender is not None
                        self.restart_sender()
                    self.release[("B", phase)].set()
                    sleep(0.15)
                    self.release[("A", phase)].set()
                for task in pending.values():
                    task.result(timeout=90)
            for label in ("warm4", "warm5"):
                cli(label)
            for label in ("A", "B"):
                cli(label, resume=True)
        initial = {row["upstream"] for row in self.received}
        assert len(initial) <= 4 and len(self.headers) == len(self.received), (len(initial), len(self.headers), len(self.received))
        if self.uppercase:
            assert initial.issubset(set(self.sessions.values())) and all(value == value.upper() for value in initial)
        targets = {}
        for label in self.labels:
            rows = [row for row in self.received if row["label"] == label]
            ids = {row["upstream"] for row in rows}
            assert len(ids) == 1, (label, "续轮改变了池 ID")
            targets[label] = ids.pop()
            for row in rows:
                text = json.dumps(row["body"]["messages"], ensure_ascii=False)
                assert all(self.marker(other) not in text for other in self.labels if other != label), "共享 ID 后历史串到另一聊天"
        assert targets["A"] == targets["B"]
        assert len(self.executions) == 4 and len({(a, b) for a, b, _, _ in self.executions}) == 4
        agents = {label: agent for label, phase, agent, _ in self.executions if phase == "child"}
        assert agents["A"] and agents["B"] and agents["A"] != agents["B"]
        assert len(deliveries) == len(received) == len(self.received)
        return {"pool_capacity": 4, "real_chats": len(self.labels), "upstream_ids": len(initial),
                "model_posts": len(self.received), "isolated_histories": True, "shared_target_pair": True,
                "tool_wait_cross_ttl": True, "agent_wait_cross_ttl": True, "unique_tool_executions": 4,
                "restart_during_wait": self.restart, "cli_version": self.version,
                "native_header_metadata_match": True, "uppercase_sessions": self.uppercase}


def main():
    """在仅回环容器中执行验收并输出合成统计。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--sender", type=Path, required=True)
    parser.add_argument("--inner-cli-version", choices=tuple(core.PROGRAMS), default="2.1.293")
    parser.add_argument("--restart-sender", action="store_true")
    parser.add_argument("--uppercase-sessions", action="store_true")
    args = parser.parse_args()
    assert Path("/.dockerenv").is_file() and {name for _, name in if_nameindex()} == {"lo"}
    fixture.install_source(trace_startup=True)
    installed = Path("/opt/flower/tui")
    source_files = {
        "images/account/" + name: installed / ("fixture_tui_source.py" if name == "tui_source.py" else name)
        for name in ("tui_source.py", "tui_session.py", "tui_sender_launch.py", "tui_cold_history.py")
    }
    source_files["services/orchestrator/tui_workspace_launch.py"] = installed / "tui_workspace_launch.py"
    digests = {}
    for relative, path in source_files.items():
        digests[relative] = sha256(path.read_bytes()).hexdigest()
        assert digests[relative] == sha256((fixture.ROOT / relative).read_bytes()).hexdigest()
    with TemporaryDirectory() as folder:
        temporary = Path(folder)
        proof = PoolProof(temporary, args.inner_cli_version, args.restart_sender, args.uppercase_sessions)
        with patch.multiple(fixture, STOCK_POLICIES=("append",), stock_model_reply=proof.reply,
                            verify_stock_client=proof.check, QuietHandler=proof.observe_model(),
                            observe_stock_delivery=stock.observe_stock_proxy):
            result = fixture.verify(args.gateway, args.sender, temporary, installed_runtime=True,
                stock_client=True, trace_startup=True, stock_managed_policy=stock.install_stock_policy,
                bind_stock_restart=proof.bind_restart, account_concurrency=4)
        binaries = {}
        for name, binary in (("gateway", args.gateway), ("sender", args.sender)):
            with binary.open("rb") as stream:
                binaries[name] = file_digest(stream, "sha256").hexdigest()
        print(json.dumps({**result, "source_sha256": digests, "binary_sha256": binaries}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
