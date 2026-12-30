"""核对冷导入边界、记录归属和工具声明。"""

from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from os import close, openpty
from pathlib import Path
import sys
from sys import executable
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

_ORCHESTRATOR_DIR = str(Path(__file__).resolve().parents[2] / "services/orchestrator")
if _ORCHESTRATOR_DIR not in sys.path:
    sys.path.insert(0, _ORCHESTRATOR_DIR)

from tui_cold_history import (
    IMPORT_BOUNDARY, ColdHistory, append_subagent_reminder, direct_input_rejection, paired_provider_messages,
    repair_native_provider_messages, sanitize_native_provider_messages,
)
from runtime_files import atomic_text
from tui_direct import _Projection
from tui_input_policy import direct_model_options
from tui_messages import MessageInputObservation, WireStep, encode
from tui_reconnect import digest
from tui_session import _Reserved
from tui_workspace_launch import (
    HistoryReplay, WorkspaceLaunchObservation, _key, _project_history_dir, _resume_path, launch_workspace_cli,
    publish_workspace_history, read_bound_history,
)

PNG_DATA = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="


class ColdHistoryTests(TestCase):
    """使用合成输入测试固定 CLI 的历史合同。"""

    def test_png_fixture_matches_verified_sample(self):
        """核对图像测试实际共用的已验证 PNG 字节。@return 无。"""
        self.assertEqual(sha256(b64decode(PNG_DATA, validate=True)).hexdigest(),
                         "5e3d382db4dd83d59aa5742793ad6b7903409e865c83bcbc54835049f043bc15")

    def setUp(self):
        """建立带已完成工具组的对话。@return 无。"""
        self.body = {
            "model": "claude-sonnet-4-6", "max_tokens": 128,
            "system": [{"type": "text", "text": "业务指令一"}, {"type": "text", "text": "业务指令二"}],
            "tools": [{"name": "LookupNote", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "上一轮输入"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_old", "name": "LookupNote", "input": {}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_old", "content": "上一轮结果"}]},
                {"role": "assistant", "content": "上一轮答复"},
                {"role": "user", "content": "本轮输入"},
            ],
        }

    def test_fixed_thinking_requires_exact_supported_shape_and_freezes_budget(self):
        """核对固定预算形状及原回执冻结模型、思考和输出上限。@return 无。"""
        thinking = {"type": "enabled", "budget_tokens": 1536, "display": "updates"}
        baseline = {**self.body, "thinking": thinking, "max_tokens": 4096}
        for model in ("claude-sonnet-4-6", "claude-opus-4-6"):
            for display, other_display in (("updates", "summarized"), ("summarized", "updates")):
                body = {**baseline, "model": model, "thinking": {**thinking, "display": display}}
                with self.subTest(model=model, display=display):
                    plan = ColdHistory.from_request(body)
                    self.assertIsNotNone(plan)
                    boundary = plan.receipt_boundary()
                    self.assertEqual(ColdHistory.from_receipt_boundary(body, boundary), plan)
                    changed = {**body["thinking"], "budget_tokens": 1792}
                    self.assertIsNone(ColdHistory.from_receipt_boundary({**body, "thinking": changed}, boundary))
                    changed = {**body["thinking"], "display": other_display}
                    self.assertIsNone(ColdHistory.from_receipt_boundary({**body, "thinking": changed}, boundary))
                    self.assertIsNone(ColdHistory.from_receipt_boundary({**body, "max_tokens": 4097}, boundary))
        for variant in (
            {"model": "claude-opus-5-5"},
            {"thinking": {"type": "enabled", "budget_tokens": 1536}},
            {"thinking": {**thinking, "display": "omitted"}},
            {"thinking": {**thinking, "budget_tokens": 1023}},
            {"thinking": {**thinking, "budget_tokens": 1536.0}},
            {"max_tokens": 1536},
            {"max_tokens": 128001},
        ):
            with self.subTest(variant=variant):
                self.assertIsNone(ColdHistory.from_request({**baseline, **variant}))

    def test_bound_history_is_idempotent_and_readable_after_restart(self):
        """核对同一绑定只写入已完成的历史，重启后由启动器读回。@return 无。"""
        plan = ColdHistory.from_request(self.body)
        self.assertEqual(plan.prompt, "本轮输入")
        self.assertEqual(plan.system, "业务指令一\n业务指令二")
        session = str(uuid4())
        work = Path("/native/workspace")
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            self.assertEqual(plan.import_session(config, work, session), session)
            history = _resume_path(stack, config, work, session, required=True)
            initial = history.read_bytes()
            restored = ColdHistory.from_request(deepcopy(self.body))
            self.assertEqual(restored.import_session(config, work, session), session)
            self.assertEqual(history.read_bytes(), initial)
            self.assertEqual(list(history.parent.iterdir()), [history])
            self.assertEqual(history.stat().st_mode & 0o777, 0o600)
            rows = [json.loads(line) for line in initial.splitlines()]
            self.assertEqual([row["type"] for row in rows], ["user", "assistant", "user", "assistant"])
            self.assertEqual([row["parentUuid"] for row in rows], [None, *[row["uuid"] for row in rows[:-1]]])
            self.assertEqual({row["sessionId"] for row in rows}, {session})
            expected = []
            for row in self.body["messages"][:-1]:
                content = row["content"]
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                expected.append({"role": row["role"], "content": content})
            self.assertEqual([row["message"] for row in rows], expected)

    def test_hot_kernel_keeps_history_publish_compatible_with_older_host(self):
        """旧宿主接收完整文本，新热核导入与原档案复用保持可用。@return 无。"""
        plan = ColdHistory.from_request(self.body)
        native = str(uuid4())
        work = Path('/native/legacy-workspace')

        def old_publish(path, value, **options):
            self.assertIsInstance(value, str)
            return atomic_text(path, value, **options)

        with TemporaryDirectory() as folder, ExitStack() as opened, \
                patch('runtime_files.ATOMIC_TEXT_PARTS_PROTOCOL', 0), \
                patch('tui_workspace_launch.atomic_text', side_effect=old_publish) as publish:
            config = Path(folder)
            self.assertEqual(plan.import_session(config, work, native), native)
            archive = _resume_path(opened, config, work, native, required=True)
            original = archive.read_bytes()
            self.assertEqual(ColdHistory.from_request(deepcopy(self.body)).import_session(config, work, native), native)
            self.assertEqual(archive.read_bytes(), original)
            publish.assert_called_once()

    def test_same_binding_reopens_through_real_pty_launcher(self):
        """以独立 PTY 子进程核对重复导入、显式恢复、自动恢复及分叉启动。@return 无。"""
        scope = (3, "测试环境", 8)
        account, environment, principal = scope
        session, native_id = "测试会话", str(uuid4())
        key = _key((scope, session))
        plan = ColdHistory.from_request(self.body)
        with TemporaryDirectory() as directory:
            storage = Path(directory)
            base = storage / "tui-workspaces"
            base.mkdir(mode=0o700)
            work = base / _key((scope, "session", session))
            work.mkdir(mode=0o700)
            binding = base / (key + ".json")
            binding.write_text(json.dumps({"session_key": key, "client_path": None, "native_session_id": native_id}))
            binding.chmod(0o600)
            config = storage / "config"
            config.mkdir(mode=0o700)
            project = _project_history_dir(config, work)
            history = project / (native_id + ".jsonl")
            workspace = {"version": 1, "work_dir": str(work), "binding_file": str(binding), "native_session_id": native_id}
            # 终端子进程只记录真实启动参数，保留历史在 CLI 提交当前问题前的状态。
            probe = (
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "assert os.isatty(0)\n"
                "Path(sys.argv[1]).write_text(json.dumps([os.getcwd(), *sys.argv[2:]]))\n"
            )

            def start(prepare=None, *, resume=None):
                reservation_id = str(uuid4())
                reservation = {"account_id": account, "environment_id": environment, "principal_id": principal,
                               "session_id": session, "reservation_id": reservation_id}
                command = {"action": "send", "reservation_id": reservation_id, "workspace": workspace}
                output = storage / reservation_id
                master, slave = openpty()
                try:
                    child = launch_workspace_cli(
                        reservation, command, program=Path(executable), arguments=["-I", "-c", probe, str(output)],
                        config_dir=config, environment={}, resume=resume, terminal_fd=slave, storage=storage,
                        prepare_history=prepare,
                    )
                    try:
                        self.assertEqual(child.wait(timeout=5), 0)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait()
                finally:
                    close(slave)
                    close(master)
                cwd, *argv = json.loads(output.read_text())
                self.assertEqual(cwd, str(work))
                return argv

            expected = ["--resume", str(history)]
            self.assertEqual(start(plan.import_session), expected)
            snapshot = history.read_bytes()
            with ThreadPoolExecutor(max_workers=4) as pool:
                retries = [pool.submit(start, plan.import_session) for _ in range(4)]
                self.assertEqual([retry.result() for retry in retries], [expected] * 4)
            self.assertEqual(start(resume=True), expected)
            self.assertEqual(start(), expected)
            self.assertEqual(list(project.iterdir()), [history])

            changed = deepcopy(self.body)
            changed["messages"][0]["content"] = "不同的确认边界"
            fork_plan = ColdHistory.from_request(changed)
            flag, path = start(fork_plan.import_session)
            self.assertEqual(flag, "--resume")
            fork = Path(path)
            self.assertNotEqual(fork, history)
            fork_snapshot = fork.read_bytes()
            for resume in (True, None):
                with self.subTest(branch=fork.stem, resume=resume):
                    restored = ColdHistory.from_request(deepcopy(changed))
                    self.assertEqual(start(restored.import_session, resume=resume), ["--resume", str(fork)])
            self.assertEqual(start(resume=True), expected)
            self.assertEqual(start(), expected)
            self.assertEqual(set(project.iterdir()), {history, fork})
            self.assertEqual(history.read_bytes(), snapshot)
            self.assertEqual(fork.read_bytes(), fork_snapshot)

    def test_reuses_previous_import_format_without_rewriting(self):
        """旧版文件沿原条件读回，新模型请求另建只含历史事实的分支。@return 无。"""
        plan = ColdHistory.from_request(self.body)
        session = str(uuid4())
        work = Path("/native/workspace")
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            plan.import_session(config, work, session)
            history = _resume_path(stack, config, work, session, required=True)
            rows = [json.loads(line) for line in history.read_bytes().splitlines()]
            rows[0].pop(IMPORT_BOUNDARY)
            for row in rows:
                if row["type"] == "assistant":
                    row["message"].update(model=plan.model, id="msg_legacy", usage={"output_tokens": 0})
            history.write_text("".join(json.dumps(row) + "\n" for row in rows))
            old_bytes = history.read_bytes()
            self.assertEqual(plan.import_session(config, work, session), session)
            changed = ColdHistory.from_request({**self.body, "model": "another-model"})
            branch = changed.import_session(config, work, session)
            self.assertNotEqual(branch, session)
            self.assertEqual(changed.import_session(config, work, session), branch)
            self.assertEqual(history.read_bytes(), old_bytes)

    def test_import_scope_changes_fork_without_overwriting_history(self):
        """消息相同且本轮有效设置有变化时，分别复用两个已发布的记录。@return 无。"""
        plan = ColdHistory.from_request(self.body)
        changed = ColdHistory.from_request({**self.body, "max_tokens": 256})
        session = str(uuid4())
        work = Path("/native/workspace")
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            self.assertEqual(plan.import_session(config, work, session), session)
            history = _resume_path(stack, config, work, session, required=True)
            snapshot = history.read_bytes()
            fork = changed.import_session(config, work, session)
            self.assertNotEqual(fork, session)
            self.assertEqual(changed.import_session(config, work, session), fork)
            self.assertEqual(plan.import_session(config, work, session), session)
            self.assertEqual(history.read_bytes(), snapshot)

    def test_concurrent_imports_preserve_winning_history(self):
        """相同并发导入复用原文件，分歧历史保留原文件并使用独立会话。@return 无。"""
        first = ColdHistory.from_request(self.body)
        changed = deepcopy(self.body)
        changed["messages"][0]["content"] = "另一条已确认的上一轮输入"
        second = ColdHistory.from_request(changed)
        work = Path("/native/workspace")
        session = str(uuid4())
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=8) as pool, ExitStack() as stack:
            config = Path(directory)
            barrier = Barrier(8)

            def prepare(plan):
                barrier.wait(timeout=5)
                observation = WorkspaceLaunchObservation()
                selected = plan.import_session(config, work, session, observation=observation)
                return selected, observation.history_published

            futures = [pool.submit(prepare, first) for _ in range(8)]
            selected = [future.result() for future in futures]
            self.assertCountEqual(selected, [(session, True)] + [(session, False)] * 7)
            original = _resume_path(stack, config, work, session, required=True)
            original_bytes = original.read_bytes()
            self.assertEqual(list(original.parent.iterdir()), [original])
            barrier = Barrier(8)
            original_retry = pool.submit(prepare, first)
            fork_attempts = [pool.submit(prepare, second) for _ in range(7)]
            selected = [future.result() for future in fork_attempts]
            fork, = {session_id for session_id, _ in selected}
            self.assertCountEqual(selected, [(fork, True)] + [(fork, False)] * 6)
            self.assertEqual(original_retry.result(), (session, False))
            self.assertNotEqual(fork, session)
            self.assertEqual(original.read_bytes(), original_bytes)
            forked = _resume_path(stack, config, work, fork, required=True)
            fork_bytes = forked.read_bytes()
            self.assertEqual(json.loads(fork_bytes.splitlines()[0])["message"]["content"][0]["text"],
                             "另一条已确认的上一轮输入")
            barrier = Barrier(8)
            futures = [pool.submit(prepare, second) for _ in range(8)]
            self.assertEqual([future.result() for future in futures], [(fork, False)] * 8)
            self.assertEqual(set(original.parent.iterdir()), {original, forked})
            self.assertEqual(forked.read_bytes(), fork_bytes)

    def test_import_forks_around_metadata_only_binding(self):
        """完整确认历史可避开只有元数据的绑定档案，重复导入复用分叉。@return 无。"""
        plan = ColdHistory.from_request(self.body)
        fresh = ColdHistory.from_request({**self.body, "messages": self.body["messages"][-1:]})
        work = Path("/native/workspace")
        session = str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            project = _project_history_dir(config, work)
            project.parent.mkdir(mode=0o700)
            project.mkdir(mode=0o700)
            original = project / (session + ".jsonl")
            snapshot = b'{"type":"permission-mode","permissionMode":"dontAsk"}\n'
            original.write_bytes(snapshot)
            original.chmod(0o600)

            with self.assertRaisesRegex(ValueError, "缺少原生主轮"):
                fresh.import_session(config, work, session)
            self.assertEqual(list(project.iterdir()), [original])
            branch = plan.import_session(config, work, session)
            self.assertNotEqual(branch, session)
            self.assertEqual(plan.import_session(config, work, session), branch)
            fork = _resume_path(stack, config, work, branch, required=True)
            self.assertEqual(set(project.iterdir()), {original, fork})
            self.assertEqual(original.read_bytes(), snapshot)

            original.write_bytes(b"{\n")
            with self.assertRaises(json.JSONDecodeError):
                plan.import_session(config, work, session)
            original.write_text(json.dumps({"type": "assistant", "cwd": "/other", "sessionId": session}) + "\n")
            with self.assertRaisesRegex(ValueError, "与当前会话工作区不匹配"):
                plan.import_session(config, work, session)
            self.assertEqual(set(project.iterdir()), {original, fork})

    def test_advanced_fork_keeps_its_bytes_and_reuses_unadvanced_revision(self):
        """已推进的分叉保持原记录，重复确认边界复用同一未推进修订。@return 无。"""
        base = ColdHistory.from_request(self.body)
        changed = deepcopy(self.body)
        changed["messages"][0]["content"] = "分叉的确认输入"
        fork_plan = ColdHistory.from_request(changed)
        work = Path("/native/workspace")
        session, other = str(uuid4()), str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            base.import_session(config, work, session)
            base.import_session(config, work, other)
            original = _resume_path(stack, config, work, session, required=True)
            original_bytes = original.read_bytes()
            first = fork_plan.import_session(config, work, session)
            forked = _resume_path(stack, config, work, first, required=True)
            last = json.loads(forked.read_bytes().splitlines()[-1])
            with forked.open("a") as output:
                output.write(json.dumps({**last, "type": "user", "parentUuid": last["uuid"], "uuid": str(uuid4()),
                                         "message": {"role": "user", "content": "当前问题"}}) + "\n")
            advanced_bytes = forked.read_bytes()
            second = fork_plan.import_session(config, work, session)
            self.assertNotIn(second, {session, first})
            restored = ColdHistory.from_request(deepcopy(changed))
            self.assertEqual(restored.import_session(config, work, session), second)
            self.assertNotIn(restored.import_session(config, work, other), {session, first, second, other})
            self.assertEqual(original.read_bytes(), original_bytes)
            self.assertEqual(forked.read_bytes(), advanced_bytes)

    def test_completed_fork_reuses_confirmed_prefix_for_the_same_question(self):
        """同一问题使用原分叉 UUID，退出后清除临时前缀。@return 无。"""
        original = ColdHistory.from_request(self.body)
        changed = deepcopy(self.body)
        changed["messages"][0]["content"] = "分叉的确认输入"
        fork = ColdHistory.from_request(changed)
        work, session = Path("/native/workspace"), str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            original.import_session(config, work, session)
            fork_id = fork.import_session(config, work, session)
            archive = _resume_path(stack, config, work, fork_id, required=True)
            prefix = archive.read_bytes()
            parent = json.loads(prefix.splitlines()[-1])["uuid"]
            with archive.open("a") as output:
                for message in ({"role": "user", "content": fork.prompt},
                                {"role": "assistant", "content": "原答复", "stop_reason": "end_turn"}):
                    entry = str(uuid4())
                    output.write(json.dumps({"type": message["role"], "uuid": entry, "parentUuid": parent,
                                             "sessionId": fork_id, "cwd": str(work), "message": message}) + "\n")
                    parent = entry
            completed = archive.read_bytes()
            with ExitStack() as replay_resources:
                replay = fork.import_session(config, work, session, replay_resources=replay_resources)
                self.assertIsInstance(replay, HistoryReplay)
                self.assertEqual(replay.native_id, fork_id)
                self.assertEqual(replay.path.read_bytes(), prefix)
                self.assertEqual(len(list(archive.parent.glob("*.jsonl"))), 2)
            self.assertFalse(replay.path.exists())
            self.assertEqual(archive.read_bytes(), completed)

            changed["messages"][-1]["content"] = "另一条当前输入"
            different = ColdHistory.from_request(changed)
            self.assertIsInstance(different.import_session(config, work, session, replay_resources=stack), str)
            self.assertEqual(len(list(archive.parent.glob("*.jsonl"))), 3)
            self.assertEqual(archive.read_bytes(), completed)

    def test_pool_cold_branches_keep_runtime_id_and_original_bytes(self):
        """两个冷历史分支共享上游身份，各自保留确认历史及原档案。@return 无。"""
        work, target = Path("/native/pool-workspace"), str(uuid4())
        first = ColdHistory.from_request(self.body)
        other = deepcopy(self.body)
        other["messages"][0]["content"] = "独立历史分支"
        second = ColdHistory.from_request(other)
        with TemporaryDirectory() as directory:
            config = Path(directory)
            self.assertEqual(first.import_session(config, work, target, fixed_session=True), target)
            active = _project_history_dir(config, work) / (target + ".jsonl")
            original = active.read_bytes()
            self.assertEqual(second.import_session(config, work, target, fixed_session=True), target)
            archives = list(active.parent.glob("pool-*.jsonl"))
            self.assertEqual([p.read_bytes() for p in archives], [original])
            current = list(map(json.loads, active.read_text().splitlines()))
            self.assertEqual({r["sessionId"] for r in current}, {target})
            self.assertEqual(current[0]["message"]["content"], [{"type": "text", "text": "独立历史分支"}])

    def test_mismatched_disk_owner_is_not_replaced_or_used(self):
        """已有文件的原生会话或目录发生变化时拒绝恢复并保留文件。@return 无。"""
        plan = ColdHistory.from_request(self.body)
        work = Path("/native/workspace")
        session = str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            plan.import_session(config, work, session)
            path = _resume_path(stack, config, work, session, required=True)
            payload = path.read_text().replace(str(work), "/native/other")
            path.write_text(payload)
            with self.assertRaisesRegex(ValueError, "工作区不匹配"):
                plan.import_session(config, work, session)
            self.assertEqual(path.read_text(), payload)

    def test_plain_first_turn_leaves_creation_to_cli_and_isolates_old_history(self):
        """纯新轮复用登记身份或另开无历史的会话，已有对话保留原字节。@return 无。"""
        previous = ColdHistory.from_request(self.body)
        fresh = ColdHistory.from_request({
            "model": self.body["model"], "max_tokens": 128,
            "messages": [{"role": "user", "content": "新问题"}],
        })
        self.assertEqual((fresh.history, fresh.system, fresh.tools), ([], "", {}))
        work = Path("/native/workspace")
        session = str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            self.assertEqual(fresh.import_session(config, work, session), session)
            self.assertIsNone(_resume_path(stack, config, work, session, required=False))
            previous.import_session(config, work, session)
            original = _resume_path(stack, config, work, session, required=True)
            payload = original.read_bytes()
            branch = fresh.import_session(config, work, session)
            self.assertNotEqual(branch, session)
            self.assertIsNone(_resume_path(stack, config, work, branch, required=False))
            self.assertEqual(original.read_bytes(), payload)

    def test_direct_repair_keeps_late_results_and_partial_current_group(self):
        """未回的旧工具以错误进入新问；迟交、部分和完整回执继续逐 ID 认领。@return 无。"""
        tools = [{"type": "tool_use", "name": "Read", "input": {}, "id": key} for key in ("a", "b")]
        start = [{"role": "user", "content": "开始"}, {"role": "assistant", "content": tools}]
        result = {"type": "tool_result", "tool_use_id": "a", "content": "已读"}
        partial = [*start, {"role": "user", "content": [result]}]
        self.assertIs(paired_provider_messages(partial), partial)
        complete = [*partial, {"role": "user", "content": [{**result, "tool_use_id": "b"}]}]
        self.assertIs(paired_provider_messages(complete), complete)
        next_question = [*partial, {"role": "assistant", "content": "已停"},
                         {"role": "user", "content": "新问题"}]
        body = {**self.body, "messages": next_question}
        original = deepcopy(body)
        plan = ColdHistory.from_request(body, direct_options={})
        self.assertTrue(plan.projected_messages)
        self.assertEqual(ColdHistory.from_receipt_boundary(body, plan.receipt_boundary(), direct_options={}), plan)
        repaired = paired_provider_messages(next_question)
        error, actual = repaired[2]["content"]
        self.assertEqual((error["tool_use_id"], error["is_error"], actual), ("b", True, result))
        self.assertEqual(body, original)
        self.assertIs(paired_provider_messages(repaired), repaired)

    def test_external_signed_history_keeps_original_on_direct_request(self):
        """普通 SDK 的签名原文只交提供方；本机不登记外部签名来源。@return 无。"""
        thought = {"type": "thinking", "thinking": "历史", "signature": "客户端提供的合成值"}
        rows = [{"role": "user", "content": "一"}, {"role": "assistant", "content": [thought]},
                {"role": "user", "content": "二"}]
        body = {**self.body, "messages": rows}
        plan = ColdHistory.from_request(body, direct_options={})
        self.assertTrue(plan.projected_messages)
        self.assertFalse(plan.recovered_models)
        self.assertNotIn(thought, plan.history[1]["content"])
        self.assertEqual(plan.provider_messages(rows)[1]["content"], [thought])
        self.assertEqual(ColdHistory.from_receipt_boundary(body, plan.receipt_boundary(), direct_options={}), plan)

    def test_direct_cache_prompt_and_deferred_tools_survive_receipt_recovery(self):
        """明确的系统指令及延迟声明在恢复后仍通过同一客户端工具 ID。@return 无。"""
        body = {**self.body, "system": [{"type": "text", "text": "规则", "cache_control": {"type": "ephemeral"}}]}
        for deferred in (True, False):
            with self.subTest(deferred=deferred):
                body["tools"] = [{"name": "Read", "input_schema": {"type": "object"}, "defer_loading": deferred}]
                plan = ColdHistory.from_request(body, direct_options={})
                self.assertEqual(plan.system, "规则")
                self.assertEqual(plan.configured_tool_declarations("mcp__flower__Read"), [
                    {**body["tools"][0], "name": "mcp__flower__Read"}])
                self.assertEqual(plan.configured_tool_declarations(), [
                    {**body["tools"][0], "name": "mcp__flower__Read"}])
                self.assertEqual(ColdHistory.from_receipt_boundary(body, plan.receipt_boundary(), direct_options={}), plan)
        body["tools"][0]["defer_loading"] = "true"
        self.assertIsNone(ColdHistory.from_request(body, direct_options={}))

    def test_unpaired_and_unsupported_inputs_use_existing_contract(self):
        """检查缺配对及扩展字段按原入口合同准入。@return 无。"""
        missing = deepcopy(self.body)
        missing["messages"][2]["content"][0]["tool_use_id"] = "toolu_other"
        self.assertIsNone(ColdHistory.from_request(missing))
        self.assertIsNone(ColdHistory.from_request({**self.body, "tool_choice": {"type": "any"}}))
        cached = deepcopy(self.body)
        cached["system"][0]["cache_control"] = {"type": "ephemeral"}
        self.assertIsNone(ColdHistory.from_request(cached))

    def test_native_historical_cache_markers_keep_block_positions_and_ttl(self):
        """相同文本上的断点依块位置核对，支持原始 TTL 缺省。@return 无。"""
        long = {"type": "ephemeral", "ttl": "1h"}
        short = {"type": "ephemeral"}
        same = {"type": "text", "text": "重复历史段"}
        cached = {**same, "cache_control": long}
        body = {**self.body, "messages": [
            {"role": "user", "content": [cached]},
            {"role": "user", "content": [same]},
            {"role": "assistant", "content": [{"type": "text", "text": "已回复", "cache_control": short}]},
            self.body["messages"][-1],
        ]}
        plan = ColdHistory.from_request(body)
        self.assertTrue(plan.has_history_cache_markers())
        native = {**body, "messages": [{"role": "user", "content": [cached, same]}, *body["messages"][2:]]}
        self.assertTrue(plan.matches_history_cache_markers(native))
        moved = deepcopy(native)
        moved["messages"][0]["content"] = [same, cached]
        self.assertFalse(plan.matches_history_cache_markers(moved))
        rewritten = deepcopy(native)
        rewritten["messages"][1]["content"][0]["cache_control"]["ttl"] = "5m"
        self.assertFalse(plan.matches_history_cache_markers(rewritten))
        self.assertFalse(plan.matches_history_cache_markers({**native, "cache_control": long}))
        self.assertFalse(plan.matches_history_cache_markers({**native, "system": [cached]}))

    def test_history_cache_native_selection_leaves_other_cache_shapes_to_existing_contract(self):
        """仅准入已验证的断点类型、数量、时长顺序及历史位置。@return 无。"""
        marker = {"type": "ephemeral", "ttl": "1h"}
        marked = {"type": "text", "text": "合成标记", "cache_control": marker}
        cases = ([marked] * 5, [{**marked, "cache_control": {"type": "ephemeral"}}, marked],
                 [{**marked, "cache_control": {**marker, "scope": "global"}}])
        for blocks in cases:
            rows = [{"role": "user", "content": blocks}, *self.body["messages"][1:]]
            self.assertIsNone(ColdHistory.from_request({**self.body, "messages": rows}))
        rows = [*self.body["messages"][:-1], {"role": "user", "content": [marked]}]
        self.assertIsNone(ColdHistory.from_request({**self.body, "messages": rows}))

    def test_forced_history_cache_ttl_preserves_original_receipt_boundary(self):
        """有效 TTL 写入原生历史，冻结边界仍核对平台政策和客户端原值。@return 无。"""
        body = deepcopy(self.body)
        body["messages"][0]["content"] = [{"type": "text", "text": "有标记的历史",
                                           "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
        plan = ColdHistory.from_request(body, cache_ttl="5m")
        forced = deepcopy(body)
        forced["messages"][0]["content"][0]["cache_control"]["ttl"] = "5m"
        self.assertTrue(plan.matches_history_cache_markers(forced))
        self.assertFalse(plan.matches_history_cache_markers(body))
        self.assertEqual(plan.history[0]["content"][0]["cache_control"]["ttl"], "1h")
        self.assertNotEqual(plan.receipt_boundary(), ColdHistory.from_request(body).receipt_boundary())
        self.assertNotEqual(plan.receipt_boundary(), ColdHistory.from_request(forced, cache_ttl="5m").receipt_boundary())
        for ttl in ("off", "5m", "1h"):
            signed = ColdHistory.from_request(body, cache_ttl=ttl)
            boundary = signed.receipt_boundary()
            self.assertEqual(ColdHistory.from_receipt_boundary(body, boundary), signed)
            self.assertIsNone(ColdHistory.from_receipt_boundary(forced, boundary))

        with TemporaryDirectory() as directory, ExitStack() as stack:
            config, work, native_id = Path(directory), Path("/native/workspace"), str(uuid4())
            self.assertEqual(plan.import_session(config, work, native_id), native_id)
            path = _resume_path(stack, config, work, native_id, required=True)
            self.assertEqual(json.loads(path.read_bytes().splitlines()[0])["message"], forced["messages"][0])

    def test_unmarked_text_allows_the_cli_to_place_cache(self):
        """普通 Messages 单文本首轮和历史均交由 CLI 选点。@return 无。"""
        first = {"model": self.body["model"], "max_tokens": 64,
                 "messages": [{"role": "user", "content": "首轮单文本"}]}
        for body in (first, self.body):
            for options in (None, {}):
                for ttl in ("off", "5m", "1h"):
                    with self.subTest(previous_messages=len(body["messages"]) - 1, options=options, ttl=ttl):
                        plan = ColdHistory.from_request(body, cache_ttl=ttl, direct_options=options)
                        self.assertEqual(plan.cache_ttl, ttl)
                        self.assertFalse(plan.explicit_cache())
                        recovered = ColdHistory.from_receipt_boundary(body, plan.receipt_boundary(), direct_options=options)
                        self.assertEqual(recovered, plan)

    def test_ignore_system_rows_preserves_receipt_boundary(self):
        """按原轮对话位置恢复工具回执。@return 无。"""
        plan = ColdHistory.from_request(self.body, "ignore", direct_options={})
        self.assertIsNotNone(plan)
        self.assertIsNone(plan.system_argument())
        receipt = {"type": "tool_result", "tool_use_id": "toolu_new", "content": "本轮结果"}
        incoming = {**self.body, "system": "本次客户端指令", "messages": [
            *self.body["messages"][:-1], {"role": "system", "content": "忽略的系统消息"},
            self.body["messages"][-1],
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_new", "name": "LookupNote", "input": {}}]},
            {"role": "user", "content": [receipt]},
        ]}
        recovered = ColdHistory.from_receipt_boundary(incoming, plan.receipt_boundary(), direct_options={})
        self.assertEqual(recovered, plan)
        resumed = recovered.resume_receipts(incoming["messages"])
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed.history[-1], {"role": "user", "content": [receipt]})
        self.assertTrue(all(row["role"] != "system" for row in resumed.history))

    def test_native_followup_preserves_thinking_on_completed_text_reply(self):
        """普通原生回复不创建工具回执，下一问保留它原有的块和签名。@return 无。"""
        previous = {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "fixture", "signature": "fixture-signature"},
            {"type": "text", "text": "前一轮答复"}]}
        history = [{"role": "user", "content": "第一问"}, previous]
        system = {"role": "system", "output_config": {"effort": "high"}, "content": "持续指令"}
        body = {**self.body, "messages": [history[0], system, previous, {"role": "user", "content": "继续"}]}
        plan = ColdHistory.from_cc(body, cache_ttl="1h", direct_options={})
        self.assertEqual(plan.history, history)
        self.assertEqual(plan.recovered_models, ())
        self.assertEqual(body["messages"][1], system)
        self.assertEqual(plan._grouped_history()[1][1], previous["content"][1:])

    def test_native_recovery_with_two_cached_tool_calls(self):
        """调用和回执可移动缓存断点，绑定仍逐一核对 ID、原参数与签名。@return 无。"""
        marker = {"type": "ephemeral"}
        thought = {"type": "thinking", "thinking": "fixture", "signature": "tool-signature"}
        first = {"type": "tool_use", "id": "one", "name": "Bash", "input": {"command": "pwd"}}
        second = {**first, "id": "two", "input": {"command": "ls"}, "cache_control": marker}
        def read_history(_read):
            self.fail("原生模型请求的历史不依赖本机已保存的响应")
        body = {**self.body, "messages": [
            {"role": "user", "content": "第一问"},
            {"role": "system", "output_config": {"effort": "high"}, "content": "既有指令"},
            {"role": "assistant", "content": [thought, {"type": "text", "text": "第一答"}]},
            {"role": "user", "content": "第二问"},
            {"role": "assistant", "content": [thought, {**first, "cache_control": marker}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "one", "content": "原回执甲"}]},
            {"role": "assistant", "content": [second]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "two", "content": "原回执乙",
                                          "is_error": False, "cache_control": marker}]},
        ]}
        def restore():
            return ColdHistory.from_cc(body, restoring_receipt=True, read_history=read_history, direct_options={})
        plan = restore()
        self.assertEqual(plan.recovered_models, ())
        self.assertEqual(plan.history[-2:], body["messages"][-2:])
        self.assertEqual(plan.history[3]["content"][0], thought)
        self.assertEqual(plan._grouped_history()[3][1], body["messages"][4]["content"][1:])
        body["messages"][-1]["content"][0]["tool_use_id"] = "one"
        self.assertIsNone(restore())
        body["messages"][-1]["content"][0]["tool_use_id"] = "two"
        second["cache_control"] = {"type": "invalid"}
        self.assertIsNone(restore())

    def test_native_child_uses_the_same_ttl_and_accepts_omitted_thinking_display(self):
        """原版子代理可用三档缓存并保留其思考显示形状。@return 无。"""
        body = {**self.body, "tools": [], "messages": self.body["messages"][-1:],
                "thinking": {"type": "adaptive", "display": "omitted"},
                "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}}
        for ttl in ("off", "5m", "1h"):
            with self.subTest(ttl=ttl):
                plan = ColdHistory.from_cc(body, cache_ttl=ttl, direct_options={})
                self.assertEqual((plan.cache_ttl, plan.thinking), (ttl, body["thinking"]))
                self.assertFalse(plan.explicit_cache())

    def test_native_document_history_projects_for_terminal_and_preserves_wire(self):
        """原生 PDF 文档在终端使用摘要，出站保留顶层及工具结果内的文档块。@return 无。"""
        document = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERg=="}}
        text = {"type": "text", "text": "合成结果"}
        placeholder = {"type": "text", "text": f"[document {digest(document)}]"}
        body = deepcopy(self.body)
        body["messages"][0]["content"] = [document]
        body["messages"][2]["content"][0]["content"] = [text, document]
        original = deepcopy(body)

        plan = ColdHistory.from_cc(body, direct_options={})
        self.assertTrue(plan.projected_messages)
        self.assertEqual(plan.history[0]["content"], [placeholder])
        self.assertEqual(plan.history[2]["content"][0]["content"], [text, placeholder])
        resumed = ColdHistory.from_cc(self.body, direct_options={}).resume_receipts(body["messages"])
        self.assertEqual(resumed.history[2]["content"][0]["content"], [text, placeholder])

        actor = SimpleNamespace(direct=True, cold_history=plan)
        handle = _Reserved(actor, "new", None, {}, body, True, encode(body), {},
                           input_observation=MessageInputObservation())
        self.assertEqual(handle.direct_options["messages"], original["messages"])
        self.assertEqual(body, original)

    def test_preserves_completed_tool_result_text_blocks(self):
        """导入旧工具结果的文本块顺序及配对，扩展块沿原入口合同。@return 无。"""
        body = deepcopy(self.body)
        result = body["messages"][2]["content"][0]
        result["content"] = [
            {"type": "text", "text": "旧工具结果第一段"},
            {"type": "text", "text": "旧工具结果第二段"},
        ]
        work, session = Path("/native/workspace"), str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            self.assertEqual(ColdHistory.from_request(body).import_session(config, work, session), session)
            path = _resume_path(stack, config, work, session, required=True)
            row = json.loads(path.read_bytes().splitlines()[2])
            self.assertEqual(row["message"], {"role": "user", "content": [result]})
        result["content"][1]["cache_control"] = {"type": "ephemeral"}
        plan = ColdHistory.from_request(body)
        self.assertTrue(plan.has_history_cache_markers())
        self.assertTrue(plan.matches_history_cache_markers(body))
        moved = deepcopy(body)
        moved["messages"][2]["content"][0]["content"].reverse()
        self.assertFalse(plan.matches_history_cache_markers(moved))
        replayed = deepcopy(body)
        replayed["messages"][2]["content"][0]["tool_use_id"] = "toolu_other"
        self.assertFalse(plan.matches_history_cache_markers(replayed))
        result["content"][1]["cache_control"]["ttl"] = "unsupported"
        self.assertIsNone(ColdHistory.from_request(body))

    def test_resumed_tool_result_text_blocks_require_exact_model_content(self):
        """发送前拒绝改写结果正文、分块或错误标志。@return 无。"""
        text = {"type": "text", "text": "重复段"}
        middle = {"type": "text", "text": "中段\n保留换行"}
        result = {"type": "tool_result", "tool_use_id": "toolu_new", "is_error": False,
                  "content": [text, middle, text]}
        continuation = [*self.body["messages"],
                        {"role": "assistant", "content": [
                            {"type": "tool_use", "id": "toolu_new", "name": "LookupNote", "input": {}}]},
                        {"role": "user", "content": [result]}]
        resumed = ColdHistory.from_request(self.body).resume_receipts(continuation)
        modeled = {"messages": deepcopy(resumed.history)}
        self.assertEqual(modeled["messages"][-1]["content"], [result])
        self.assertTrue(resumed.matches_history_tool_text_blocks(modeled))
        incoming = modeled["messages"][-1]["content"][0]
        incoming["content"] = [text, middle]
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))
        incoming["content"] = [middle, text, text]
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))
        incoming["content"] = [text, middle, text]
        incoming.pop("is_error")
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))

    def test_resumed_tool_result_nested_cache_requires_original_tool_and_block_position(self):
        """按原调用 ID 核对重复文本中的断点位置及 TTL。@return 无。"""
        text = {"type": "text", "text": "重复段"}
        marked = {**text, "cache_control": {"type": "ephemeral", "ttl": "5m"}}
        tool_ids = ("toolu_new", "toolu_other")
        results = [
            {"type": "tool_result", "tool_use_id": tool_ids[0], "content": [marked, text], "is_error": False},
            {"type": "tool_result", "tool_use_id": tool_ids[1], "content": [text, text], "is_error": True},
        ]
        messages = [*self.body["messages"],
                    {"role": "assistant", "content": [
                        {"type": "tool_use", "id": tool_id, "name": "LookupNote", "input": {}} for tool_id in tool_ids]},
                    {"role": "user", "content": results}]
        resumed = ColdHistory.from_request(self.body).resume_receipts(messages)
        modeled = {"messages": deepcopy(resumed.history)}
        self.assertTrue(resumed.matches_history_tool_text_blocks(modeled))
        first, second = modeled["messages"][-1]["content"]
        first["content"] = [text, marked]
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))
        first["content"] = [{**marked, "cache_control": {"type": "ephemeral", "ttl": "1h"}}, text]
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))
        first["content"] = [text, text]
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))
        second["content"] = [marked, text]
        self.assertFalse(resumed.matches_history_tool_text_blocks(modeled))

    def test_resumed_tool_result_outer_cache_requires_original_fields_and_effective_ttl(self):
        """核对外层有效 TTL、原 ID 和结果字段，保留内层断点。@return 无。"""
        body = deepcopy(self.body)
        marker = {"type": "ephemeral", "ttl": "5m"}
        body["messages"][2]["content"][0]["cache_control"] = marker
        plan = ColdHistory.from_request(body, cache_ttl="1h")
        result = {"type": "tool_result", "tool_use_id": "toolu_new", "is_error": False,
                  "cache_control": marker, "content": [{"type": "text", "text": "结果", "cache_control": marker}]}
        messages = [*body["messages"],
                    {"role": "assistant", "content": [
                        {"type": "tool_use", "id": "toolu_new", "name": "LookupNote", "input": {}}]},
                    {"role": "user", "content": [result]}]
        resumed = plan.resume_receipts(messages)
        modeled = {"messages": deepcopy(resumed.history)}
        self.assertFalse(resumed.matches_history_cache_markers(modeled))
        effective_marker = {**marker, "ttl": "1h"}
        modeled["messages"][2]["content"][0]["cache_control"] = effective_marker
        observed = modeled["messages"][-1]["content"][0]
        observed["cache_control"] = effective_marker
        self.assertTrue(resumed.matches_history_cache_markers(modeled))
        self.assertTrue(resumed.matches_history_tool_text_blocks(modeled))
        observed.pop("is_error")
        self.assertFalse(resumed.matches_history_cache_markers(modeled))
        observed["is_error"] = False
        observed["tool_use_id"] = "toolu_other"
        self.assertFalse(resumed.matches_history_cache_markers(modeled))
        result["cache_control"] = {"type": "ephemeral", "ttl": "unsupported"}
        self.assertIsNone(plan.resume_receipts(messages))

    def test_outer_cache_marker_requires_original_json_error_flag(self):
        """核对缺省和布尔错误标志，拒绝等值数字冒充布尔。@return 无。"""
        for fields, changed in (({"is_error": False}, 0), ({"is_error": True}, 1), ({}, False)):
            with self.subTest(fields=fields, changed=changed):
                body = deepcopy(self.body)
                result = body["messages"][2]["content"][0]
                result.update(fields, cache_control={"type": "ephemeral"})
                plan = ColdHistory.from_request(body)
                self.assertIsNotNone(plan)
                self.assertTrue(plan.matches_history_cache_markers(body))
                modeled = deepcopy(body)
                modeled["messages"][2]["content"][0]["is_error"] = changed
                self.assertFalse(plan.matches_history_cache_markers(modeled))

    def test_completed_empty_results_keep_content_shape_when_resumed(self):
        """核对空结果的三种入站形状、旧归属及回执冻结。@return 无。"""
        for fields in ({}, {"content": []}, {"content": ""}, {"is_error": True}):
            with self.subTest(fields=fields):
                body = deepcopy(self.body)
                result = body["messages"][2]["content"][0]
                result.pop("content")
                result.update(fields)
                plan = ColdHistory.from_request(body)
                self.assertTrue(plan.matches_history_empty_tool_results(body))
                changed = deepcopy(body)
                changed["messages"][2]["content"][0]["content"] = None
                self.assertIsNone(ColdHistory.from_request(changed))
                self.assertFalse(plan.matches_history_empty_tool_results(changed))

                new_result = {"type": "tool_result", "tool_use_id": "toolu_new", **fields}
                continuation = [*body["messages"],
                                {"role": "assistant", "content": [
                                    {"type": "tool_use", "id": "toolu_new", "name": "LookupNote", "input": {}}]},
                                {"role": "user", "content": [new_result]}]
                resumed = plan.resume_receipts(continuation)
                self.assertEqual(resumed.history[2]["content"], [result])
                self.assertEqual(resumed.history[-1]["content"], [new_result])
                modeled = {"messages": deepcopy(resumed.history)}
                self.assertTrue(resumed.matches_history_empty_tool_results(modeled))
                modeled["messages"][-1]["content"][0]["content"] = [] if fields.get("content") == "" else ""
                self.assertFalse(resumed.matches_history_empty_tool_results(modeled))

    def test_completed_tool_result_images_keep_content_and_ownership(self):
        """核对旧工具图文的原位置、归属及内嵌来源。@return 无。"""
        body = deepcopy(self.body)
        result = body["messages"][2]["content"][0]
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_DATA}}
        result["content"] = [{"type": "text", "text": "第一段\n第二行"}, image, deepcopy(image)]
        result["is_error"] = False
        plan = ColdHistory.from_request(body)
        self.assertIsNotNone(plan)
        self.assertTrue(plan.matches_history_tool_images(body))

        changed = deepcopy(body)
        changed_result = changed["messages"][2]["content"][0]
        changed_result["content"].reverse()
        self.assertFalse(plan.matches_history_tool_images(changed))
        changed_result["content"] = deepcopy(result["content"])
        changed_result["is_error"] = 0
        self.assertFalse(plan.matches_history_tool_images(changed))
        del changed_result["is_error"]
        self.assertFalse(plan.matches_history_tool_images(changed))
        changed_result["is_error"] = True
        self.assertFalse(plan.matches_history_tool_images(changed))
        error_plan = ColdHistory.from_request(changed)
        self.assertTrue(error_plan.matches_history_tool_images(changed))
        self.assertEqual(error_plan.provider_messages(changed["messages"])[2], changed["messages"][2])
        changed_result["is_error"] = False
        changed_result["tool_use_id"] = "toolu_different"
        self.assertFalse(plan.matches_history_tool_images(changed))
        changed_result["tool_use_id"] = "toolu_old"
        changed_result["content"][1]["source"] = {"type": "url", "url": "https://example.invalid/image.png"}
        self.assertFalse(plan.matches_history_tool_images(changed))
        self.assertIsNone(ColdHistory.from_request(changed))
        explicit = deepcopy(body)
        del result["is_error"]
        implicit = ColdHistory.from_request(body)
        self.assertTrue(implicit.matches_history_tool_images(body))
        self.assertFalse(implicit.matches_history_tool_images(explicit))

    def test_forced_ttl_preserves_nested_history_and_validates_effective_order(self):
        """平台强制 TTL 沿旧合同只改直接断点，按出站顺序校验混合前缀。@return 无。"""
        body = deepcopy(self.body)
        result = body["messages"][2]["content"][0]
        result["content"] = [{"type": "text", "text": "旧工具结果", "cache_control": {"type": "ephemeral"}}]
        for ttl in ("5m", "1h"):
            nested = ColdHistory.from_request(body, cache_ttl=ttl)
            self.assertTrue(nested.matches_history_cache_markers(body))
            self.assertEqual(ColdHistory.from_receipt_boundary(body, nested.receipt_boundary()), nested)

        body["messages"][0]["content"] = [{"type": "text", "text": "旧用户",
                                           "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
        plan = ColdHistory.from_request(body, cache_ttl="5m")
        effective = deepcopy(body)
        effective["messages"][0]["content"][0]["cache_control"]["ttl"] = "5m"
        self.assertTrue(plan.matches_history_cache_markers(effective))
        effective["messages"][2]["content"][0]["content"][0]["cache_control"]["ttl"] = "5m"
        self.assertFalse(plan.matches_history_cache_markers(effective))
        self.assertIsNone(ColdHistory.from_receipt_boundary(effective, plan.receipt_boundary()))
        result["content"][0]["cache_control"]["ttl"] = "1h"
        self.assertIsNone(ColdHistory.from_request(body, cache_ttl="5m"))
        self.assertIsNotNone(ColdHistory.from_request(body, cache_ttl="1h"))

    def test_split_assistant_and_user_rows_preserve_the_closed_tool_group(self):
        """相邻同角色历史保留原始内容，整组回执须在下一助理轮之前闭合。@return 无。"""
        body = deepcopy(self.body)
        messages = body["messages"]
        other_call = {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_other", "name": "LookupNote", "input": {}}]}
        other_result = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_other", "content": "第二个历史结果"}]}
        messages.insert(2, other_call)
        messages.insert(4, other_result)
        plan = ColdHistory.from_request(body)
        self.assertEqual(plan.history, messages[:-1])
        work, session = Path("/native/workspace"), str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            self.assertEqual(plan.import_session(config, work, session), session)
            path = _resume_path(stack, config, work, session, required=True)
            recorded = [json.loads(line)["message"] for line in path.read_bytes().splitlines()]
            self.assertEqual(recorded[1:3], [
                {"role": "assistant", "content": [*messages[1]["content"], *other_call["content"]]},
                {"role": "user", "content": [*messages[3]["content"], *other_result["content"]]},
            ])
            self.assertEqual(plan.history, messages[:-1])
        messages[4], messages[5] = messages[5], messages[4]
        self.assertIsNone(ColdHistory.from_request(body))

    def test_current_text_boundaries_are_part_of_the_tool_receipt(self):
        """冻结本轮文本块的顺序与边界，对照同一字符串的不同切分。@return 无。"""
        body = deepcopy(self.body)
        current = [{"type": "text", "text": part} for part in ("本轮", "输入")]
        body["messages"][-1]["content"] = current
        plan = ColdHistory.from_request(body)
        self.assertEqual(plan.submitted_blocks(), current)
        self.assertEqual(plan.receipt_boundary()["digest"], digest([plan._scope(), plan.history, ("本轮", "输入")]))
        self.assertNotEqual(plan.receipt_boundary(), ColdHistory.from_request(self.body).receipt_boundary())

    def test_replace_distinguishes_omitted_and_empty_system(self):
        """省略保留工作正文，显式空值使用空的原生替换文件。@return 无。"""
        body = deepcopy(self.body)
        self.assertEqual(ColdHistory.from_request(body, "replace").system_argument(),
                         ("--system-prompt-file", "业务指令一\n业务指令二"))
        del body["system"]
        self.assertIsNone(ColdHistory.from_request(body, "replace").system_argument())
        for value in ("", []):
            self.assertEqual(ColdHistory.from_request({**body, "system": value}, "replace").system_argument(),
                             ("--system-prompt-file", ""))

    def test_instruction_location_uses_the_cli_role_and_exact_text(self):
        """核对系统原文与提醒角色，用户引述及工具结果不能代替已组装指令。@return 无。"""
        system = "业务指令一\n业务指令二"
        reminder = f"<system-reminder>\n{system}\n</system-reminder>"
        direct = {"type": "text", "text": reminder}
        for policy in ("append", "replace"):
            plan = ColdHistory.from_request(self.body, policy)
            self.assertEqual(plan.observed_instruction_location({
                "system": [{"type": "text", "text": system}], "messages": [],
            }), "system")
            self.assertIsNone(plan.observed_instruction_location({
                "system": f"用户引述 {system}", "messages": [{"role": "user", "content": [direct]}],
            }))
            appended = {"system": [{"type": "text", "text": f"合成原生默认正文\n\n{system}"}], "messages": []}
            self.assertEqual(plan.observed_instruction_location(appended), "system" if policy == "append" else None)
        plan = ColdHistory.from_request(self.body, "user_reminder")
        self.assertEqual(plan.observed_instruction_location({
            "messages": [{"role": "user", "content": [direct]}],
        }), "user_reminder")
        self.assertIsNone(plan.observed_instruction_location({"system": system, "messages": [
            {"role": "assistant", "content": [direct]},
            {"role": "user", "content": [{"type": "tool_result", "content": [direct]}]},
        ]}))
        self.assertIsNone(ColdHistory.from_request({**self.body, "system": ""}, "replace")
                          .observed_instruction_location({"system": system, "messages": []}))

    def test_reminder_is_added_only_to_first_suitable_user_message(self):
        """导入优先附在首条用户消息，纯新轮保留原始问题和提醒顺序。@return 无。"""
        marker = "<system-reminder>\n业务指令一\n业务指令二\n</system-reminder>"
        plan = ColdHistory.from_request(self.body, "user_reminder")
        self.assertEqual(plan.submitted_prompt(), "本轮输入")
        self.assertIsNone(plan.system_argument())
        work = Path("/native/workspace")
        session = str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            plan.import_session(config, work, session)
            path = _resume_path(stack, config, work, session, required=True)
            rows = [json.loads(line) for line in path.read_bytes().splitlines()]
            self.assertEqual(rows[0]["message"]["content"], [
                {"type": "text", "text": "上一轮输入"}, {"type": "text", "text": marker},
            ])
            self.assertEqual(rows[2]["message"]["content"], self.body["messages"][2]["content"])
            self.assertEqual(path.read_text().count("<system-reminder>"), 1)
        fresh = ColdHistory.from_request({**self.body, "messages": self.body["messages"][-1:]}, "user_reminder")
        self.assertEqual(fresh.submitted_prompt(), f"本轮输入\n\n{marker}")

    def test_subagent_prompt_locations_preserve_original_receipt_plan(self):
        """组合默认系统词、原有提醒和公开工具回执时核对独立落点。@return 无。"""
        text = "Use subagents when explicitly requested."
        body = {**self.body, "messages": self.body["messages"][-1:]}
        plan = ColdHistory.from_request(body, "user_reminder")
        with_reminder = replace(plan, subagent_prompt=("user_reminder", text))
        reminder = f"<system-reminder>\n{text}\n</system-reminder>"
        self.assertEqual(with_reminder.submitted_prompt(), f"{plan.submitted_prompt()}\n\n{reminder}")
        self.assertEqual(with_reminder.receipt_boundary(), plan.receipt_boundary())
        projected = append_subagent_reminder(self.body["messages"][:-2], reminder)
        self.assertEqual(projected[-1], self.body["messages"][2])
        self.assertIs(append_subagent_reminder(projected, reminder), projected)
        self.assertEqual(projected[0]["content"][-1], {"type": "text", "text": reminder})
        with_system = replace(plan, subagent_prompt=("system", text))
        self.assertEqual(with_system.system_argument(), ("--append-system-prompt-file", text))
        self.assertEqual(with_system.submitted_prompt(), plan.submitted_prompt())
        replacement = ColdHistory.from_request(body, "replace")
        combined = replace(replacement, subagent_prompt=("system", text))
        self.assertEqual(combined.system_argument(),
                         ("--system-prompt-file", replacement.system + "\n\n" + text))

    def test_subagent_reminder_anchors_first_user_and_shifts_cache_control(self):
        """子代理提醒锚定首条真实用户消息并顺移尾部 cache_control，多轮前缀保持字节稳定。"""
        text = "Use subagents when explicitly requested."
        reminder = f"<system-reminder>\n{text}\n</system-reminder>"
        mark_1h = {"type": "ephemeral", "ttl": "1h"}
        mark_5m = {"type": "ephemeral", "ttl": "5m"}

        # 首轮带 cache_control：顺移到提醒块上，不新增断点、不遗留未缓存尾块。
        turn1 = [{"role": "user", "content": [{"type": "text", "text": "第一问", "cache_control": mark_1h}]}]
        out1 = append_subagent_reminder(turn1, reminder)
        self.assertEqual(out1, [{
            "role": "user",
            "content": [
                {"type": "text", "text": "第一问"},
                {"type": "text", "text": reminder, "cache_control": mark_1h},
            ],
        }])
        self.assertIs(append_subagent_reminder(out1, reminder), out1)

        # 第二轮工具回执、第三轮新用户输入：仍锚定在首条真实用户消息，新用户轮断点保持不动。
        turn2 = [
            {"role": "user", "content": [{"type": "text", "text": "第一问"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok", "cache_control": mark_5m}]},
        ]
        out2 = append_subagent_reminder(turn2, reminder)
        self.assertEqual(out2[0]["content"], [{"type": "text", "text": "第一问"}, {"type": "text", "text": reminder}])
        self.assertEqual(out2[2], turn2[2])

        turn3 = [
            *turn2,
            {"role": "assistant", "content": [{"type": "text", "text": "已读完"}]},
            {"role": "user", "content": [{"type": "text", "text": "第二问", "cache_control": mark_5m}]},
        ]
        out3 = append_subagent_reminder(turn3, reminder)
        self.assertEqual(out3[:3], out2)
        self.assertEqual(out3[4], turn3[4])

        # 跳过前置系统通知与工具结果，锚定到首条真实用户输入。
        prefixed = [
            {"role": "user", "content": [{"type": "text", "text": "<system-reminder>\nmeta\n</system-reminder>"}]},
            {"role": "user", "content": [{"type": "text", "text": "[SYSTEM NOTIFICATION - NOT USER INPUT]\ndone"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t0", "content": "prev"}]},
            {"role": "user", "content": [{"type": "text", "text": "真正首问", "cache_control": mark_5m}]},
            {"role": "assistant", "content": [{"type": "text", "text": "收到"}]},
            {"role": "user", "content": [{"type": "text", "text": "真正二问", "cache_control": mark_5m}]},
        ]
        out_prefixed = append_subagent_reminder(prefixed, reminder)
        self.assertEqual(out_prefixed[:3], prefixed[:3])
        self.assertEqual(out_prefixed[3]["content"], [
            {"type": "text", "text": "真正首问"},
            {"type": "text", "text": reminder, "cache_control": mark_5m},
        ])
        self.assertEqual(out_prefixed[5], prefixed[5])

        # 多轮冷历史：subagent_reminder 锚定到历史首条用户消息，不再重复拼入当前轮，且与缓存断点校验一致。
        cached_body = deepcopy(self.body)
        cached_body["messages"][0]["content"] = [{"type": "text", "text": "上一轮输入", "cache_control": mark_1h}]
        multi = replace(ColdHistory.from_request(cached_body, "ignore", direct_options={}),
                        subagent_prompt=("user_reminder", text))
        self.assertEqual(multi.submitted_prompt(), "本轮输入")
        self.assertEqual(multi.submitted_blocks(), [{"type": "text", "text": "本轮输入"}])
        grouped = multi._grouped_history()
        self.assertEqual(grouped[0], ("user", [
            {"type": "text", "text": "上一轮输入"},
            {"type": "text", "text": reminder, "cache_control": mark_1h},
        ]))
        native_like = {"messages": [{"role": role, "content": content} for role, content in grouped]}
        self.assertTrue(multi.matches_history_cache_markers(native_like))
        # provider_messages 叠加 user_reminder + subagent_reminder 时同样顺移断点且不增断点。
        user_rem_plan = replace(ColdHistory.from_request(cached_body, "user_reminder", direct_options={}),
                                subagent_prompt=("user_reminder", text))
        combined_msgs = append_subagent_reminder(user_rem_plan.provider_messages(cached_body["messages"]), reminder)
        self.assertEqual(combined_msgs[0]["content"], [
            {"type": "text", "text": "上一轮输入"},
            {"type": "text", "text": user_rem_plan._reminder()},
            {"type": "text", "text": reminder, "cache_control": mark_1h},
        ])
        self.assertEqual(combined_msgs[-1], cached_body["messages"][-1])

    def test_mcp_only_advertises_this_sessions_declarations(self):
        """检查 MCP 只提供本次准入的定义，执行由原回执链处理。@return 无。"""
        body = deepcopy(self.body)
        for name in ("Lookup-Note", "Lookup_Note"):
            body["tools"].append({"name": name, "input_schema": {"type": "object"}})
        plan = ColdHistory.from_request(body)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(plan.mcp(request)["result"]["tools"], [
            {"name": name, "description": "", "inputSchema": {"type": "object"}}
            for name in ("LookupNote", "Lookup-Note", "Lookup_Note")
        ])
        self.assertEqual(list(plan.tools), ["mcp__flower__LookupNote", "mcp__flower__Lookup-Note", "mcp__flower__Lookup_Note"])
        self.assertIn("error", plan.mcp({**request, "method": "tools/call"}))

    def test_custom_tool_type_is_equivalent_at_receipt_boundaries(self):
        """核对当前与旧摘要下的类型等价、真实声明及原有 MCP 契约。@return 无。"""
        tool, = self.body["tools"]
        body = {**self.body, "tools": [{**tool, "type": "custom"}]}
        explicit = ColdHistory.from_request(body)
        implicit = ColdHistory.from_request(self.body)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(explicit.mcp(request), implicit.mcp(request))
        self.assertEqual(explicit.receipt_boundary(), implicit.receipt_boundary())
        for incoming, current in ((body, explicit), (self.body, implicit)):
            for original in (explicit, implicit):
                self.assertTrue(original.matches_receipt_plan(current))
                self.assertEqual(ColdHistory.from_receipt_boundary(incoming, original.receipt_boundary()), current)
                self.assertTrue(current.matches_receipt_plan(
                    ColdHistory.from_receipt_boundary(incoming, original.receipt_boundary(legacy=True)),
                ))
        self.assertEqual(ColdHistory.from_receipt_boundary(
            self.body, explicit.receipt_boundary(legacy=True),
        ), explicit)
        second = {**tool, "name": "SetTag"}
        first_form = {**body, "tools": [body["tools"][0], second]}
        second_form = {**body, "tools": [tool, {**second, "type": "custom"}]}
        first = ColdHistory.from_request(first_form)
        other = ColdHistory.from_request(second_form)
        self.assertEqual(first.receipt_boundary(), other.receipt_boundary())
        self.assertEqual(ColdHistory.from_receipt_boundary(second_form, first.receipt_boundary(legacy=True)), first)
        for changed in (
            [], [{**tool, "type": None}], [{**tool, "type": "text_editor_20250728"}],
            [{**tool, "name": "DifferentTool"}], [{**tool, "description": "不同说明"}],
            [{**tool, "input_schema": {"type": "string"}}], [tool, second],
        ):
            with self.subTest(changed=changed):
                modified = {**body, "tools": changed}
                self.assertFalse(explicit.matches_receipt_plan(ColdHistory.from_request(modified)))
                self.assertIsNone(ColdHistory.from_receipt_boundary(modified, explicit.receipt_boundary()))
                self.assertIsNone(ColdHistory.from_receipt_boundary(modified, explicit.receipt_boundary(legacy=True)))

    def test_output_effort_matches_the_frozen_root_scope(self):
        """只有原生交互 CLI 已支持的强度进入原生计划。@return 无。"""
        expected = ColdHistory.from_request({**self.body, "output_config": {"effort": "low"}})
        self.assertEqual(expected.effort, "low")
        self.assertNotEqual(expected.receipt_boundary(), ColdHistory.from_request(self.body).receipt_boundary())
        for output in ({"effort": "unknown"}, {"format": {"type": "json_schema", "schema": {}}}):
            self.assertIsNone(ColdHistory.from_request({**self.body, "output_config": output}))

    def test_explicit_adaptive_display_is_frozen(self):
        """已验证的自适应思考配置随根轮冻结。@return 无。"""
        updates = {"type": "adaptive", "display": "updates"}
        summarized = {"type": "adaptive", "display": "summarized"}
        for model in ("claude-sonnet-4-6", "claude-opus-5-5"):
            for thinking, alternate in ((updates, summarized), (summarized, updates)):
                with self.subTest(model=model, thinking=thinking):
                    body = {**self.body, "model": model, "thinking": thinking}
                    plan = ColdHistory.from_request(body)
                    boundary = plan.receipt_boundary()
                    self.assertEqual(plan.thinking, thinking)
                    self.assertEqual(ColdHistory.from_receipt_boundary(body, boundary), plan)
                    for substitution in (alternate, {"type": "disabled"}):
                        self.assertIsNone(ColdHistory.from_receipt_boundary({**body, "thinking": substitution}, boundary))
                    for changed in ({"type": "adaptive"}, {**thinking, "display": "omitted"}):
                        self.assertIsNone(ColdHistory.from_request({**body, "thinking": changed}))
        self.assertIsNone(ColdHistory.from_request({**self.body, "model": "claude-haiku-4-5", "thinking": summarized}))

    def test_signed_tool_recovery_retains_only_the_observed_model(self):
        """只恢复有已登记模型的签名工具组，并核对实际出站签名。@return 无。"""
        root = {**self.body, "thinking": {"type": "adaptive", "display": "summarized"}}
        plan = ColdHistory.from_request(root)
        thinking = {"type": "thinking", "thinking": "合成摘要", "signature": "合成签名"}
        tool = {"type": "tool_use", "id": "toolu_new", "name": "LookupNote", "input": {}}
        messages = [*root["messages"], {"role": "assistant", "content": [thinking, tool]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_new", "content": "回执"}]}]
        self.assertIsNone(plan.resume_receipts(messages))
        self.assertIsNone(plan.resume_receipts(messages, signed_tool_models={"toolu_other": self.body["model"]}))
        recovered = plan.resume_receipts(messages, signed_tool_models={"toolu_new": "claude-opus-5-5"})
        work, session = Path("/native/workspace"), str(uuid4())
        with TemporaryDirectory() as directory, ExitStack() as stack:
            config = Path(directory)
            recovered.import_session(config, work, session)
            path = _resume_path(stack, config, work, session, required=True)
            archived = [json.loads(line)["message"] for line in path.read_text().splitlines()]
        self.assertEqual(archived[-2]["model"], "claude-opus-5-5")
        self.assertEqual(set(archived[-2]), {"role", "content", "model"})
        self.assertTrue(all(set(row) == {"role", "content"} for row in [*archived[:-2], archived[-1]]))
        self.assertTrue(recovered.matches_recovered_signatures({"messages": archived}))
        archived[-2]["content"][0]["signature"] = "改写签名"
        self.assertFalse(recovered.matches_recovered_signatures({"messages": archived}))

    def test_bound_signature_reads_only_matching_response_model(self):
        """分行归档与回执摘要复用同一来源，冲突和缺失继续拒绝。@return 无。"""
        body = deepcopy(self.body)
        signature = {"type": "thinking", "thinking": "合成思考", "signature": "合成签名"}
        tool, = body["messages"][1]["content"]
        body["messages"][1]["content"].insert(0, signature)
        model = "claude-opus-5-5"
        native_tool = {**tool, "name": "mcp__flower__" + tool["name"]}
        archive = [{"type": "assistant",
                    "message": {"role": "assistant", "id": "msg_archive", "model": model, "content": [block]}}
                   for block in (signature, native_tool)]

        def sources(*archives):
            return lambda read: (read(iter(rows)) for rows in archives)

        self.assertIsNone(ColdHistory.from_request(body))
        plan = ColdHistory.from_request(body, read_history=sources(archive))
        self.assertIsNotNone(plan)
        self.assertEqual(plan.recovered_models, ((1, model),))
        boundary = json.loads(json.dumps(plan.receipt_boundary()))
        self.assertEqual(ColdHistory.from_receipt_boundary(body, boundary), plan)

        rejections = [
            [archive[0]],
            [{**row, "message": {**row["message"], "id": None}} for row in archive],
            [archive[0], {**archive[1], "message": {**archive[1]["message"], "id": "different"}}],
            [*archive, *({**row, "message": {**row["message"], "id": "msg_other", "model": self.body["model"]}}
                         for row in archive)],
        ]
        for observed in rejections:
            self.assertIsNone(ColdHistory.from_request(body, read_history=sources(observed)))
        # 即使两份归档使用同一个响应 ID，也不能把分属两档的响应片段拼成来源。
        self.assertIsNone(ColdHistory.from_request(body, read_history=sources(archive[:1], archive[1:])))
        self.assertIsNone(ColdHistory.from_request(body, read_history=sources(archive, rejections[-1][2:])))
        self.assertEqual(ColdHistory.from_request(body, read_history=sources(archive, archive)), plan)
        changed = deepcopy(body)
        changed["messages"][1]["content"][1]["input"] = {"different": True}
        self.assertIsNone(ColdHistory.from_request(changed, read_history=sources(archive)))
        self.assertIsNone(ColdHistory.from_receipt_boundary(changed, boundary))

    def test_signed_history_retains_client_mcp_namespace(self):
        """签名来源、导入和出站均保留客户端命名空间。@return 无。"""
        body = deepcopy(self.body)
        name = "mcp__flower__LookupNote"
        native_name = "mcp__flower__" + name
        body["tools"][0]["name"] = name
        signature = {"type": "thinking", "thinking": "合成思考", "signature": "合成签名"}
        tool, = body["messages"][1]["content"]
        tool["name"] = name
        body["messages"][1]["content"].insert(0, signature)
        model = "claude-opus-5-5"
        archive = [{"type": "assistant", "message": {"role": "assistant", "id": "msg_archive", "model": model,
                    "content": [signature, {**tool, "name": native_name}]}}]

        def read_history(read):
            return [read(iter(archive))]

        plan = ColdHistory.from_request(body, read_history=read_history)
        self.assertIsNotNone(plan)
        self.assertEqual(ColdHistory.from_receipt_boundary(body, plan.receipt_boundary()), plan)
        for wrong_name in ("LookupNote", "mcp__notes__LookupNote", native_name):
            with self.subTest(name=wrong_name):
                changed = deepcopy(body)
                changed["messages"][1]["content"][1]["name"] = wrong_name
                self.assertIsNone(ColdHistory.from_request(changed, read_history=read_history))

        current = {**tool, "id": "toolu_new"}
        messages = [*body["messages"], {"role": "assistant", "content": [signature, current]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_new", "content": "回执"}]}]
        resumed = plan.resume_receipts(messages, signed_tool_models={"toolu_new": model})
        self.assertIsNotNone(resumed)
        for history in (plan, resumed):
            archived = [{"role": role, "content": content} for role, content in history._grouped_history()]
            groups = [row["content"] for row in archived if row["role"] == "assistant"
                      and any(block["type"] == "thinking" for block in row["content"])]
            self.assertTrue(all(group[1]["name"] == native_name for group in groups))
            self.assertTrue(history.matches_recovered_signatures({"messages": archived}))
            groups[-1][1] = {**groups[-1][1], "name": name}
            self.assertFalse(history.matches_recovered_signatures({"messages": archived}))

    def test_bound_signature_discards_corrupt_archive_alongside_healthy_archive(self):
        """归档中无关工具名类型错误时仅丢弃该档的全部签名来源。@return 无。"""
        body = deepcopy(self.body)
        signature = {"type": "thinking", "thinking": "合成思考", "signature": "合成签名"}
        tool, = body["messages"][1]["content"]
        body["messages"][1]["content"].insert(0, signature)
        scope = (1, "合成环境", 2)
        session = "合成会话"
        reservation = dict(zip(("account_id", "environment_id", "principal_id"), scope, strict=True), session_id=session)
        native = str(uuid4())
        key = _key((scope, session))
        with TemporaryDirectory() as directory:
            storage = Path(directory)
            base = storage / "tui-workspaces"
            work = base / _key((scope, "session", session))
            base.mkdir(mode=0o700)
            work.mkdir(mode=0o700)
            binding = base / (key + ".json")
            binding.write_text(json.dumps({"session_key": key, "native_session_id": native, "client_path": None}))
            binding.chmod(0o600)
            config = storage / "tui-sessions" / native / "home/.claude"
            boundary = "a" * 64

            def publish(model, *, corrupt=False):
                def render(selected):
                    def row(response, content):
                        return {"type": "assistant", "sessionId": selected, "cwd": str(work),
                                "message": {"role": "assistant", "id": response, "model": model, "content": content}}

                    first = {"type": "user", "sessionId": selected, "cwd": str(work), IMPORT_BOUNDARY: boundary}
                    rows = [first, row("msg_signed", [signature]), row("msg_signed", [tool])]
                    if corrupt:
                        rows.append(row("msg_unrelated", [{**tool, "id": "toolu_unrelated", "name": None}]))
                    return "".join(json.dumps(item) + "\n" for item in rows)

                return publish_workspace_history(config, work, native, lambda _: False, render, boundary=boundary)

            self.assertEqual(publish("claude-opus-5-5"), native)
            self.assertNotEqual(publish(body["model"], corrupt=True), native)
            read_history = partial(read_bound_history, reservation, storage)
            plan = ColdHistory.from_request(body, read_history=read_history)
            self.assertIsNotNone(plan)
            self.assertEqual(plan.recovered_models, ((1, "claude-opus-5-5"),))
            (_project_history_dir(config, work) / (native + ".jsonl")).unlink()
            self.assertIsNone(ColdHistory.from_request(body, read_history=read_history))

    def test_explicit_auto_tool_choice_preserves_parallel_permission(self):
        """自动选择进入原生合同并随原工具组冻结。@return 无。"""
        choice = {"type": "auto", "disable_parallel_tool_use": False}
        bodies = (self.body, {**self.body, "tool_choice": {"type": "auto"}}, {**self.body, "tool_choice": choice})
        plans = [ColdHistory.from_request(body) for body in bodies]
        self.assertEqual(len({plan.receipt_boundary()["digest"] for plan in plans}), 3)
        for original in plans:
            native = {"tools": list(original.tools.values())}
            self.assertTrue(original.matches_tool_choice(native))
            self.assertTrue(original.matches_tool_choice({**native, "tool_choice": choice}))
            self.assertFalse(original.matches_tool_choice({"tools": []}))
            for body, current in zip(bodies, plans, strict=True):
                self.assertTrue(original.matches_receipt_plan(current))
                self.assertEqual(ColdHistory.from_receipt_boundary(body, original.receipt_boundary()), original)
        plan = plans[0]
        for other in ({"type": "none"}, {"type": "tool", "name": "LookupNote"},
                      {**choice, "disable_parallel_tool_use": True}, {**choice, "disable_parallel_tool_use": 0}):
            with self.subTest(other=other):
                self.assertFalse(plan.matches_tool_choice({**native, "tool_choice": other}))
                self.assertIsNone(ColdHistory.from_request({**self.body, "tool_choice": other}))

    def test_hot_receipt_plan_distinguishes_schema_boolean_from_number(self):
        """自动工具选择等价时，声明中的布尔值仍必须属于原根轮。@return 无。"""
        body = deepcopy(self.body)
        body["tools"][0]["input_schema"] = {
            "type": "object", "properties": {"options": {"type": "object", "additionalProperties": False}},
        }
        original = ColdHistory.from_request(body)
        changed = deepcopy(body)
        changed["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": False}
        options = {"additionalProperties": False, "type": "object"}
        changed["tools"][0]["input_schema"]["properties"]["options"] = options
        self.assertTrue(original.matches_receipt_plan(ColdHistory.from_request(changed)))
        options["additionalProperties"] = 0
        self.assertFalse(original.matches_receipt_plan(ColdHistory.from_request(changed)))

    def test_explicit_none_tool_choice_requires_empty_tools_at_both_boundaries(self):
        """无工具的显式 none 只接受模型请求的等价表示。@return 无。"""
        choice = {"type": "none"}
        without_tools = {key: value for key, value in self.body.items() if key != "tools"}
        for body in (without_tools, {**without_tools, "tools": []}):
            plan = ColdHistory.from_request({**body, "tool_choice": choice})
            self.assertEqual(plan.tools, {})
            for native in ({}, {"tools": []}, {"tools": [], "tool_choice": choice}):
                self.assertTrue(plan.matches_tool_choice(native))
            for native in ({"tools": self.body["tools"]}, {"tools": None}, {"tool_choice": None},
                           {"tools": [], "tool_choice": {"type": "auto"}}):
                self.assertFalse(plan.matches_tool_choice(native))
        for other in (None, {"type": "none", "name": "LookupNote"}, {"type": "auto"}):
            self.assertIsNone(ColdHistory.from_request({**without_tools, "tool_choice": other}))
        self.assertIsNone(ColdHistory.from_request({**self.body, "tool_choice": choice}))

    def test_only_matching_inline_image_enters_native_input(self):
        """历史和本轮的内嵌图像须匹配声明格式。@return 无。"""
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                  "data": PNG_DATA}}
        raw = deepcopy(self.body)
        raw["messages"][0]["content"] = [{"type": "text", "text": "历史图像"}, picture]
        self.assertEqual(ColdHistory.from_request(raw).history[0]["content"][-1], picture)
        current = {**raw, "messages": raw["messages"][:1]}
        self.assertEqual(ColdHistory.from_request(current).submitted_blocks(), raw["messages"][0]["content"])
        image_only = {**raw, "messages": [{"role": "user", "content": [picture]}]}
        self.assertEqual(ColdHistory.from_request(image_only).submitted_blocks(), [picture])
        for source in ({"type": "url", "url": "https://example.invalid/picture.png"},
                       {**picture["source"], "data": "invalid base64"},
                       {**picture["source"], "media_type": "image/jpeg"},
                       {**picture["source"], "media_type": []},
                       {**picture["source"], "media_type": "image/webp", "data": "UklGRiQAAABXQVZF"}):
            with self.subTest(source=source):
                raw["messages"][0]["content"][-1] = {"type": "image", "source": source}
                self.assertIsNone(ColdHistory.from_request(raw))
                self.assertIsNone(ColdHistory.from_request(current))

    def test_current_image_keeps_cache_markers_in_confirmed_history(self):
        """本轮图像可和历史断点共存。@return 无。"""
        marker = {"type": "ephemeral", "ttl": "1h"}
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_DATA}}
        body = deepcopy(self.body)
        body["messages"][0]["content"] = [{"type": "text", "text": "历史文本", "cache_control": marker}]
        body["messages"][-1]["content"] = [picture]
        plan = ColdHistory.from_request(body)
        self.assertEqual(plan.submitted_blocks(), [picture])
        self.assertTrue(plan.matches_history_cache_markers(body))
        self.assertEqual(ColdHistory.from_receipt_boundary(body, plan.receipt_boundary()), plan)
        body["messages"][-1]["content"] = [{**picture, "cache_control": marker}]
        self.assertFalse(plan.matches_history_cache_markers(body))
        self.assertEqual(ColdHistory.from_request(body).submitted_blocks(), body["messages"][-1]["content"])

    def test_image_cache_markers_survive_current_history_and_tool_content(self):
        """图片断点在当前、历史和工具结果中保留原表示，非法标记继续拒绝。@return 无。"""
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_DATA}}
        for marker in (None, {"type": "ephemeral"}, {"type": "ephemeral", "ttl": "5m"},
                       {"type": "ephemeral", "ttl": "1h"}):
            with self.subTest(marker=marker):
                image = picture if marker is None else {**picture, "cache_control": marker}
                body = {**self.body, "messages": [{"role": "user", "content": [image]}]}
                plan = ColdHistory.from_request(body)
                self.assertEqual(plan.submitted_blocks(), [image])
                self.assertEqual(ColdHistory.from_receipt_boundary(body, plan.receipt_boundary()), plan)
                history = deepcopy(self.body)
                history["messages"][0]["content"] = [image]
                history["messages"][2]["content"][0]["content"] = [image]
                imported = ColdHistory.from_request(history)
                self.assertEqual(imported.history, history["messages"][:-1])
                self.assertTrue(imported.matches_history_cache_markers(history))
                self.assertTrue(imported.matches_history_tool_images(history))
                if marker is not None:
                    changed = deepcopy(history)
                    del changed["messages"][2]["content"][0]["content"][0]["cache_control"]
                    self.assertFalse(imported.matches_history_cache_markers(changed))
        for marker in (None, {}, {"type": "other"}, {"type": "ephemeral", "ttl": "unsupported"},
                       {"type": "ephemeral", "scope": "global"}):
            with self.subTest(invalid=marker):
                body = {**self.body, "messages": [{"role": "user", "content": [{**picture, "cache_control": marker}]}]}
                self.assertIsNone(ColdHistory.from_request(body))

    def test_native_cc_preserves_system_auto_cache_within_breakpoint_budget(self):
        """native_cc 在总断点<=4且TTL单调时保留内层 system 自动缓存，超限/冲突及普通 API 仍禁用。@return 无。"""
        long = {"type": "ephemeral", "ttl": "1h"}
        short = {"type": "ephemeral", "ttl": "5m"}
        implied = {"type": "ephemeral"}
        system = [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345;"},
            {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude.", "cache_control": long},
            {"type": "text", "text": "主会话系统指令正文。", "cache_control": long},
        ]
        tool = {"name": "Read", "description": "读取文件", "input_schema": {"type": "object"}}
        base = {
            "model": self.body["model"],
            "max_tokens": 128,
            "stream": True,
            "system": system,
            "tools": [tool],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "历史问题", "cache_control": long}]},
                {"role": "assistant", "content": [{"type": "text", "text": "历史答复"}]},
                {"role": "user", "content": [{"type": "text", "text": "总结当前进度"}]},
            ],
        }

        # 1. away_summary / 冷历史含 1 个历史 1h 断点：1 + 2(system) = 3 <= 4，保留内层自动缓存
        away = ColdHistory.from_cc(base, cache_ttl="1h", direct_options={})
        self.assertTrue(away.has_history_cache_markers())
        self.assertFalse(away.explicit_cache())

        # 2. 常规多轮含 2 个消息断点（历史 + 本轮）：2 + 2(system) = 4 <= 4，保留内层自动缓存
        two_marks = deepcopy(base)
        two_marks["messages"][-1]["content"][0]["cache_control"] = long
        self.assertFalse(ColdHistory.from_cc(two_marks, cache_ttl="1h", direct_options={}).explicit_cache())

        # 3. 混合 TTL：system 1h -> messages 5m 单调合法，保留内层自动缓存
        mixed = deepcopy(base)
        mixed["messages"][0]["content"][0]["cache_control"] = short
        mixed["messages"][-1]["content"][0]["cache_control"] = short
        self.assertFalse(ColdHistory.from_cc(mixed, cache_ttl="1h", direct_options={}).explicit_cache())

        # 4. tools(1) + messages(2) = 3，加上内层 system(2) 将达 5 > 4 -> 必须禁用内层自动缓存
        tools_overflow = deepcopy(two_marks)
        tools_overflow["tools"] = [{**tool, "cache_control": long}]
        self.assertTrue(ColdHistory.from_cc(tools_overflow, cache_ttl="1h", direct_options={}).explicit_cache())

        # 5. 消息级 role=system 行断点计入总预算：2 对话 + 1 system 行 = 3 -> 禁用；ignore_system_prompt 剥离后仅 2 -> 放行
        system_row = deepcopy(two_marks)
        system_row["messages"].insert(1, {
            "role": "system",
            "content": [{"type": "text", "text": "中途规则", "cache_control": long}],
        })
        self.assertTrue(ColdHistory.from_cc(system_row, cache_ttl="1h", direct_options={}).explicit_cache())
        self.assertFalse(
            ColdHistory.from_cc(system_row, cache_ttl="1h", direct_options={}, ignore_system_prompt=True).explicit_cache()
        )

        # 6. 顶层 cache_control 占用 1 槽位：root(1)+messages(1)=2 放行；root(1)+tools(1)+messages(1)=3 禁用
        with_root = {**base, "cache_control": long}
        self.assertFalse(ColdHistory.from_cc(with_root, cache_ttl="1h", direct_options={}).explicit_cache())
        with_root_overflow = {**with_root, "tools": [{**tool, "cache_control": long}]}
        self.assertTrue(ColdHistory.from_cc(with_root_overflow, cache_ttl="1h", direct_options={}).explicit_cache())

        # 7. sub2api 策略自动补 2 个消息断点，与 tools(1) 合计 3 -> 3+2=5>4 禁用
        sub2api_body = {
            **base,
            "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
            "tools": [{**tool, "cache_control": long}],
            "messages": [
                {"role": "user", "content": "第一问"},
                {"role": "assistant", "content": "第一答"},
                {"role": "user", "content": "第二问"},
                {"role": "assistant", "content": "第二答"},
                {"role": "user", "content": "第三问"},
            ],
        }
        self.assertTrue(ColdHistory.from_cc(
            sub2api_body, cache_ttl="1h", direct_options={},
            body_policy={"sub2api": True, "ttl": "1h", "adaptive": False},
        ).explicit_cache())

        # 8. TTL 单调顺序保护：tools 5m 不能早于 system 1h/off；messages/嵌套 1h 不能晚于 system 5m/off
        tool_short = {**base, "tools": [{**tool, "cache_control": short}], "messages": [{"role": "user", "content": "首轮"}]}
        self.assertTrue(ColdHistory.from_cc(tool_short, cache_ttl="1h", direct_options={}).explicit_cache())
        self.assertTrue(ColdHistory.from_cc(tool_short, cache_ttl="off", direct_options={}).explicit_cache())
        self.assertFalse(ColdHistory.from_cc(tool_short, cache_ttl="5m", direct_options={}).explicit_cache())

        nested_1h = {
            **base,
            "messages": [
                {"role": "user", "content": "查一下"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                              "content": [{"type": "text", "text": "结果", "cache_control": long}]}]},
                {"role": "assistant", "content": "完成"},
                {"role": "user", "content": "继续"},
            ],
        }
        self.assertTrue(ColdHistory.from_cc(nested_1h, cache_ttl="5m", direct_options={}).explicit_cache())
        self.assertFalse(ColdHistory.from_cc(nested_1h, cache_ttl="off", direct_options={}).explicit_cache())
        self.assertFalse(ColdHistory.from_cc(nested_1h, cache_ttl="1h", direct_options={}).explicit_cache())

        # 9. FORCE_PROMPT_CACHING_5M 将顶层 1h 重写为 5m，与 cache_ttl='5m' 一致，可放行自动缓存
        with patch.dict("os.environ", {"FORCE_PROMPT_CACHING_5M": "1"}):
            self.assertFalse(ColdHistory.from_cc(base, cache_ttl="5m", direct_options={}).explicit_cache())

        # 10. 约束 A：普通非 CC API（native_cc=False）带显式历史断点必须继续返回 True 禁用内层自动缓存
        ordinary = {
            "model": self.body["model"],
            "max_tokens": 128,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "保留明确断点", "cache_control": implied}]},
                {"role": "assistant", "content": "已收到"},
                {"role": "user", "content": "下一轮"},
            ],
        }
        ordinary_plan = ColdHistory.from_request(ordinary, cache_ttl="1h", direct_options={})
        self.assertFalse(ordinary_plan.native_cc)
        self.assertTrue(ordinary_plan.explicit_cache())

    def test_native_cc_tool_reference_results_project_for_terminal_and_keep_provider_blocks(self):
        """原生 CC 历史中的 ToolSearch tool_reference 块可投影冷导入，非法结构与普通 API 继续拒绝。@return 无。"""
        marker_1h = {"type": "ephemeral", "ttl": "1h"}
        refs = [
            {"type": "tool_reference", "tool_name": "mcp__plugin_playwright_playwright__browser_navigate"},
            {"type": "tool_reference", "tool_name": "Monitor", "cache_control": marker_1h},
        ]
        body = {
            "model": self.body["model"],
            "max_tokens": 128,
            "stream": True,
            "system": [
                {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.354.5be; cc_entrypoint=cli;"},
                {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            ],
            "tools": [
                {"name": "ToolSearch", "input_schema": {"type": "object"}},
                {"name": "Bash", "input_schema": {"type": "object"}},
            ],
            "messages": [
                {"role": "user", "content": "打开本地页面检查"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_search", "name": "ToolSearch", "input": {"query": "playwright"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_search", "content": refs},
                ]},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_bash", "name": "Bash", "input": {"command": "true"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_bash", "content": "命令转入后台"},
                ]},
                {"role": "system", "content": [
                    {"type": "text", "text": "One of your commands was slow.", "cache_control": {"type": "ephemeral"}},
                ]},
            ],
        }
        plan = ColdHistory.from_cc(body, restoring_receipt=True, cache_ttl="1h", direct_options={})
        self.assertIsNotNone(plan)
        self.assertTrue(plan.projected_messages)
        projected_items = plan.history[2]["content"][0]["content"]
        self.assertEqual([item["type"] for item in projected_items], ["text", "text"])
        self.assertTrue(all(item["text"].startswith("[tool_reference ") for item in projected_items))
        # 原生消息仍保留原 tool_reference 块，嵌套 1h 断点与 cache_ttl='5m' 冲突时须禁用自动缓存。
        self.assertEqual(body["messages"][2]["content"][0]["content"], refs)
        self.assertFalse(plan.explicit_cache())
        self.assertTrue(ColdHistory.from_cc(body, restoring_receipt=True, cache_ttl="5m", direct_options={}).explicit_cache())

        # 使用尚未投影的同轮计划恢复含原始 tool_reference 块的消息，确认投影生效且原 1h 断点在 5m 策略下禁用自动缓存。
        plain_body = deepcopy(body)
        plain_body["messages"][2]["content"][0]["content"] = "普通工具结果"
        unprojected_5m = ColdHistory.from_cc(plain_body, restoring_receipt=True, cache_ttl="5m", direct_options={})
        self.assertIsNotNone(unprojected_5m)
        self.assertFalse(unprojected_5m.projected_messages)
        resumed = unprojected_5m.resume_receipts(body["messages"][:-1])
        self.assertIsNotNone(resumed)
        self.assertTrue(resumed.projected_messages)
        self.assertEqual([item["type"] for item in resumed.history[2]["content"][0]["content"]], ["text", "text"])
        self.assertTrue(resumed.explicit_cache())

        # 非法 tool_reference 块继续拒绝。
        for bad in (
            {"type": "tool_reference"},
            {"type": "tool_reference", "tool_name": ""},
            {"type": "tool_reference", "tool_name": "Monitor", "extra": True},
            {"type": "tool_reference", "tool_name": "Monitor", "cache_control": {"type": "invalid"}},
        ):
            with self.subTest(bad=bad):
                broken = deepcopy(body)
                broken["messages"][2]["content"][0]["content"] = [bad]
                self.assertIsNone(ColdHistory.from_cc(broken, restoring_receipt=True, direct_options={}))

        # 普通非 CC API（native_cc=False）不投影 tool_reference。
        ordinary = {
            "model": self.body["model"],
            "max_tokens": 128,
            "tools": body["tools"],
            "messages": [*body["messages"][:3], {"role": "assistant", "content": "收到"}, {"role": "user", "content": "继续"}],
        }
        self.assertIsNone(ColdHistory.from_request(ordinary, direct_options={}))

    def test_paired_provider_messages_preserves_parallel_tool_results_across_system_rows(self):
        """并行工具回执间夹有消息级 system 行时，paired_provider_messages 不重复补入错误回执，真实缺失仍修复。@return 无。"""
        refs = [{"type": "tool_reference", "tool_name": "Monitor"}]
        parallel = [
            {"role": "user", "content": "并发查两项"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_a", "name": "ToolSearch", "input": {"query": "monitor"}},
                {"type": "tool_use", "id": "toolu_b", "name": "Bash", "input": {"command": "true"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_a", "content": refs},
            ]},
            {"role": "system", "content": [{"type": "text", "text": "Intermediate notice."}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_b", "content": "ok"},
            ]},
            {"role": "assistant", "content": "都查完了"},
            {"role": "user", "content": "继续"},
        ]
        repaired = paired_provider_messages(parallel)
        self.assertEqual(repaired, parallel)
        result_ids = [
            block["tool_use_id"]
            for row in repaired if row["role"] == "user"
            for block in (row["content"] if isinstance(row["content"], list) else ())
            if block.get("type") == "tool_result"
        ]
        self.assertEqual(result_ids, ["toolu_a", "toolu_b"])

        # 若确实缺少 toolu_b 回执即进入下一 assistant 轮，跨 system 行仍须补齐唯一一条错误回执。
        interrupted = [*parallel[:4], parallel[5], parallel[6]]
        fixed = paired_provider_messages(interrupted)
        fixed_ids = [block["tool_use_id"] for block in fixed[2]["content"] if block.get("type") == "tool_result"]
        self.assertEqual(fixed_ids, ["toolu_b", "toolu_a"])
        self.assertTrue(fixed[2]["content"][0]["is_error"])

    def test_text_block_citations_project_for_terminal_and_keep_provider_blocks(self):
        """断流落盘的 text.citations=null 及合法引用数组在终端投影剥离，出站直发原样透传以保住缓存。@return 无。"""
        citation = {
            "type": "char_location",
            "cited_text": "build ok",
            "document_index": 0,
            "start_char_index": 0,
            "end_char_index": 8,
        }
        marker = {"type": "ephemeral", "ttl": "1h"}
        body = {
            "model": self.body["model"],
            "max_tokens": 128,
            "stream": True,
            "system": [
                {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.354.5be; cc_entrypoint=cli;"},
                {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            ],
            "metadata": {
                "user_id": json.dumps({
                    "device_id": "a" * 64,
                    "account_uuid": "",
                    "session_id": str(uuid4()),
                }),
            },
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "跑构建"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "true"}},
                ]},
                {"role": "user", "content": [{
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": [{"type": "text", "text": "日志片段", "citations": None}],
                }]},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "已引用结果", "citations": [citation], "cache_control": marker},
                ]},
                {"role": "user", "content": "看看内网构建"},
                {"role": "assistant", "content": [{"type": "text", "text": "内网构", "citations": None}]},
                {"role": "user", "content": "继续"},
            ],
        }
        original = deepcopy(body)
        plan = ColdHistory.from_cc(body, cache_ttl="1h", direct_options={})
        self.assertIsNotNone(plan)
        self.assertTrue(plan.projected_messages)
        # 终端投影剥离 citations 并保留原 cache_control；不污染原始 body。
        self.assertEqual(plan.history[2]["content"][0]["content"], [{"type": "text", "text": "日志片段"}])
        self.assertEqual(plan.history[3]["content"], [{"type": "text", "text": "已引用结果", "cache_control": marker}])
        self.assertEqual(plan.history[5]["content"], [{"type": "text", "text": "内网构"}])
        self.assertEqual(body, original)

        # 出站直发消息保持原 citations 与原字节对象，不破坏前序缓存前缀。
        actor = SimpleNamespace(direct=True, cold_history=plan)
        handle = _Reserved(actor, "new", None, {}, body, True, encode(body), {"input_format": "claude_code"},
                           input_observation=MessageInputObservation())
        self.assertEqual(handle.direct_options["messages"], original["messages"])

        # 助手结尾的 citations: null 对话同样可通过 terminal_dialogue / from_cc 续写。
        assistant_tail = {**body, "messages": body["messages"][:-1]}
        tail_plan = ColdHistory.from_cc(assistant_tail, cache_ttl="1h", direct_options={})
        self.assertIsNotNone(tail_plan)
        self.assertTrue(tail_plan.projected_messages)

        # 工具回执冷恢复路径也兼容新增消息中的 citations: null（覆盖 native_cc 与普通直发 API 两条路径）。
        plain_receipt_body = deepcopy(body)
        plain_receipt_body["messages"] = [
            body["messages"][0],
            {"role": "assistant", "content": [
                {"type": "text", "text": "先查一下"},
                {"type": "tool_use", "id": "toolu_r", "name": "Bash", "input": {"command": "true"}},
            ]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_r", "content": "ok"}]},
        ]
        unprojected_cc = ColdHistory.from_cc(plain_receipt_body, restoring_receipt=True, cache_ttl="1h", direct_options={})
        self.assertIsNotNone(unprojected_cc)
        self.assertFalse(unprojected_cc.projected_messages)
        resumed = unprojected_cc.resume_receipts([
            plain_receipt_body["messages"][0],
            {"role": "assistant", "content": [
                {"type": "text", "text": "先查一下", "citations": None},
                {"type": "tool_use", "id": "toolu_r", "name": "Bash", "input": {"command": "true"}},
            ]},
            {"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": "toolu_r",
                "content": [{"type": "text", "text": "ok", "citations": None}],
            }]},
        ])
        self.assertIsNotNone(resumed)
        self.assertTrue(resumed.projected_messages)
        self.assertEqual(resumed.history[1]["content"][0], {"type": "text", "text": "先查一下"})
        self.assertEqual(resumed.history[2]["content"][0]["content"], [{"type": "text", "text": "ok"}])

        # 普通直发 API 同样放行合法 citations 并在出站保留原块；旧非直发模式仍保持拒绝。
        ordinary = {
            "model": self.body["model"],
            "max_tokens": 128,
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "第一问"},
                {"role": "assistant", "content": [{"type": "text", "text": "半截答复", "citations": None}]},
                {"role": "user", "content": "继续"},
            ],
        }
        self.assertIsNone(ColdHistory.from_request(ordinary))
        ordinary_plan = ColdHistory.from_request(ordinary, direct_options={})
        self.assertIsNotNone(ordinary_plan)
        self.assertTrue(ordinary_plan.projected_messages)
        self.assertEqual(ordinary_plan.history[1]["content"], [{"type": "text", "text": "半截答复"}])
        ordinary_resumed = ordinary_plan.resume_receipts([
            *ordinary["messages"],
            {"role": "assistant", "content": [
                {"type": "text", "text": "接着查", "citations": None},
                {"type": "tool_use", "id": "toolu_ord", "name": "Bash", "input": {"command": "true"}},
            ]},
            {"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": "toolu_ord",
                "content": [{"type": "text", "text": "ok", "citations": None}],
            }]},
        ])
        self.assertIsNotNone(ordinary_resumed)
        self.assertEqual(ordinary_resumed.history[3]["content"][0], {"type": "text", "text": "接着查"})
        self.assertEqual(ordinary_resumed.history[4]["content"][0]["content"], [{"type": "text", "text": "ok"}])

        # 非法 citations 类型或额外未知键继续 fail-closed 拒绝。
        for bad in (
            {"type": "text", "text": "内网构", "citations": "bad"},
            {"type": "text", "text": "内网构", "citations": [123]},
            {"type": "text", "text": "内网构", "citations": {"k": "v"}},
            {"type": "text", "text": "内网构", "citations": None, "extra": True},
        ):
            with self.subTest(bad=bad):
                broken = deepcopy(body)
                broken["messages"][5]["content"] = [bad]
                self.assertIsNone(ColdHistory.from_cc(broken, cache_ttl="1h", direct_options={}))

    def test_native_cc_mid_response_incomplete_thinking_and_empty_text_self_heal_without_breaking_prefix(self):
        """原生 CC 断流残留的无签名思考块、带 display 思考块、空文本与空助手行定点自愈，且不改动前序合法签名。@return 无。"""
        marker = {"type": "ephemeral", "ttl": "1h"}
        valid_thought = {"type": "thinking", "thinking": "前序完整思考", "signature": "sig-prefix-keep"}
        base_body = {
            "model": self.body["model"],
            "max_tokens": 128,
            "stream": True,
            "system": [
                {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.354.5be; cc_entrypoint=cli;"},
                {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            ],
            "metadata": {
                "user_id": json.dumps({
                    "device_id": "b" * 64,
                    "account_uuid": "",
                    "session_id": str(uuid4()),
                }),
            },
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "第一问"},
                {"role": "assistant", "content": [valid_thought, {"type": "text", "text": "第一轮完整回复"}]},
                {"role": "user", "content": "第二问"},
            ],
        }

        cases = [
            (
                "unsigned_thinking_with_text_and_display",
                [
                    {"type": "thinking", "thinking": "思考到一半", "signature": "", "display": "summarized"},
                    {"type": "text", "text": "内网构", "citations": None},
                ],
                [
                    {"type": "text", "text": "思考到一半"},
                    {"type": "text", "text": "内网构", "citations": None},
                ],
            ),
            (
                "missing_signature_thinking",
                [{"type": "thinking", "thinking": "缺签名思考"}],
                [{"type": "text", "text": "缺签名思考"}],
            ),
            (
                "empty_omitted_thinking_only",
                [{"type": "thinking", "thinking": "", "signature": "", "display": "omitted"}],
                [{"type": "text", "text": "(content removed)"}],
            ),
            (
                "signed_thinking_with_leaked_display_keeps_signature",
                [
                    {"type": "thinking", "thinking": "已签名思考", "signature": "sig-tail", "display": "summarized"},
                    {"type": "text", "text": "正文"},
                ],
                [
                    {"type": "thinking", "thinking": "已签名思考", "signature": "sig-tail"},
                    {"type": "text", "text": "正文"},
                ],
            ),
            (
                "empty_redacted_thinking_and_empty_text_preserve_cache_control",
                [
                    {"type": "redacted_thinking", "data": ""},
                    {"type": "text", "text": "有效正文"},
                    {"type": "text", "text": "", "citations": None, "cache_control": marker},
                ],
                [
                    {"type": "text", "text": "有效正文", "cache_control": marker},
                ],
            ),
            (
                "empty_assistant_list",
                [],
                [{"type": "text", "text": "(content removed)"}],
            ),
            (
                "empty_assistant_string",
                "",
                [{"type": "text", "text": "(content removed)"}],
            ),
        ]

        for label, broken_content, expected_outbound in cases:
            with self.subTest(case=label):
                body = deepcopy(base_body)
                body["messages"].extend([
                    {"role": "assistant", "content": broken_content},
                    {"role": "user", "content": "继续"},
                ])
                plan = ColdHistory.from_cc(body, cache_ttl="1h", direct_options={})
                self.assertIsNotNone(plan)
                self.assertTrue(plan.projected_messages)
                actor = SimpleNamespace(direct=True, cold_history=plan)
                handle = _Reserved(actor, "new", None, {}, body, True, encode(body), {"input_format": "claude_code"},
                                   input_observation=MessageInputObservation())
                out = handle.direct_options["messages"]
                # 前序合法签名思考块一字节未动，确保历史缓存前缀不受影响。
                self.assertEqual(out[1]["content"][0], valid_thought)
                self.assertEqual(out[3]["content"], expected_outbound)

        # 前置空无签名思考块与中断 tool_use 同行时，移除空块后仍能精确对齐并补齐中断错误回执。
        combo = deepcopy(base_body)
        combo["messages"].extend([
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "", "signature": "", "display": "omitted"},
                {"type": "tool_use", "id": "toolu_mid", "name": "Bash", "input": {"command": "ls"}},
            ]},
            {"role": "user", "content": "继续"},
        ])
        combo_plan = ColdHistory.from_cc(combo, cache_ttl="1h", direct_options={})
        self.assertIsNotNone(combo_plan)
        self.assertTrue(combo_plan.projected_messages)
        repaired = repair_native_provider_messages(combo["messages"])
        self.assertEqual(repaired[1]["content"][0], valid_thought)
        self.assertEqual(repaired[3]["content"], [
            {"type": "tool_use", "id": "toolu_mid", "name": "Bash", "input": {"command": "ls"}},
        ])
        self.assertEqual(repaired[4]["content"][0]["type"], "tool_result")
        self.assertEqual(repaired[4]["content"][0]["tool_use_id"], "toolu_mid")
        self.assertTrue(repaired[4]["content"][0]["is_error"])

        # 合法无损历史直接返回原对象（零拷贝）。
        clean = [*base_body["messages"], {"role": "assistant", "content": "好"}, {"role": "user", "content": "下轮"}]
        self.assertIs(sanitize_native_provider_messages(clean), clean)

        # 嵌套在 tool_result.content[] 中的空文本块也被清理；整条空用户输入与非法扩展思考块继续拒绝。
        nested_empty = deepcopy(base_body)
        nested_empty["messages"].extend([
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_n", "name": "Bash", "input": {"command": "true"}},
            ]},
            {"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": "toolu_n",
                "content": [{"type": "text", "text": ""}, {"type": "text", "text": "ok"}],
            }]},
            {"role": "assistant", "content": "收到"},
            {"role": "user", "content": "继续"},
        ])
        self.assertIsNotNone(ColdHistory.from_cc(nested_empty, cache_ttl="1h", direct_options={}))
        self.assertEqual(
            sanitize_native_provider_messages(nested_empty["messages"])[4]["content"][0]["content"],
            [{"type": "text", "text": "ok"}],
        )

        # 空用户当前输入不伪造占位，保持拒绝。
        empty_user = deepcopy(base_body)
        empty_user["messages"][-1] = {"role": "user", "content": [{"type": "text", "text": ""}]}
        self.assertIsNone(ColdHistory.from_cc(empty_user, cache_ttl="1h", direct_options={}))

        # 带未知键或非法字段类型的思考块继续 fail-closed 拒绝。
        for bad_thought in (
            {"type": "thinking", "thinking": "x", "signature": "", "unknown": True},
            {"type": "thinking", "thinking": 123, "signature": ""},
            {"type": "redacted_thinking", "data": "", "extra": 1},
        ):
            with self.subTest(bad_thought=bad_thought):
                bad_body = deepcopy(base_body)
                bad_body["messages"].extend([
                    {"role": "assistant", "content": [bad_thought]},
                    {"role": "user", "content": "继续"},
                ])
                self.assertIsNone(ColdHistory.from_cc(bad_body, cache_ttl="1h", direct_options={}))

        # 普通非 CC API（native_cc=False）不执行原生残缺思考/空文本自愈。
        ordinary_broken = {
            "model": self.body["model"],
            "max_tokens": 128,
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "半截", "signature": ""}]},
                {"role": "user", "content": "继续"},
            ],
        }
        self.assertIsNone(ColdHistory.from_request(ordinary_broken, direct_options={}))

    def test_native_system_tool_addition_admitted_with_inline_tools_and_cache_budget(self):
        """原生 CC 消息级 system 行的 tool_addition 准入、动态工具调用校验、ignore 策略保真与非法结构拒收。@return 无。"""
        marker = {"type": "ephemeral", "ttl": "1h"}
        added_def = {
            "name": "mcp__plugin_playwright_playwright__browser_click",
            "description": "Perform click on a web page",
            "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}}},
        }
        direct_def = {
            "name": "mcp__plugin_playwright_playwright__browser_wait_for",
            "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        }
        addition_wrapped = {
            "type": "tool_addition",
            "tool": {"type": "tool_definition", "definition": added_def},
        }
        addition_cached = {
            "type": "tool_addition",
            "tool": direct_def,
            "cache_control": marker,
        }
        body = {
            "model": self.body["model"],
            "max_tokens": 128,
            "stream": True,
            "system": [
                {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.354.792; cc_entrypoint=cli;"},
                {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            ],
            "metadata": {
                "user_id": json.dumps({
                    "device_id": "c" * 64,
                    "account_uuid": "",
                    "session_id": str(uuid4()),
                }),
            },
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "打开页面点击按钮"},
                {"role": "system", "output_config": {"effort": "high"}, "content": "本轮约束"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_read", "name": "Read", "input": {}, "cache_control": marker},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_read", "content": "已读取"},
                ]},
                {"role": "system", "content": [
                    {"type": "text", "text": "The following tools just became available:"},
                    addition_wrapped,
                    addition_cached,
                ]},
            ],
        }
        reservation = {
            "input_format": "claude_code",
            "model_headers": {
                "anthropic-beta": "claude-code-20250219,mid-conversation-tool-changes-2026-07-01,inline-tools-2026-09-15",
            },
            "model_header_policy": 1,
        }
        original = deepcopy(body)

        # 1. replace 策略：准入通过，原 system 行（含文本与 tool_addition）透传出站，handle.tools 含新增工具。
        plan = ColdHistory.from_cc(body, restoring_receipt=True, cache_ttl="1h", direct_options={})
        self.assertIsNotNone(plan)
        self.assertFalse(plan.explicit_cache())
        actor = SimpleNamespace(direct=True, cold_history=plan)
        handle = _Reserved(actor, "new", None, {}, body, True, encode(body), reservation,
                           input_observation=MessageInputObservation())
        self.assertEqual(handle.direct_options["messages"], original["messages"])
        self.assertEqual(
            [tool["name"] for tool in handle.tools],
            ["Read", added_def["name"], direct_def["name"]],
        )
        self.assertIn("mid-conversation-tool-changes-2026-07-01", handle.model_betas)
        self.assertIn("inline-tools-2026-09-15", handle.model_betas)

        # 2. WireStep 与直发 _Projection 均认可模型调用动态追加工具，并继续拒绝未声明工具。
        step = WireStep(handle.tools)
        step.observe({"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
            "content": [], "usage": {"input_tokens": 1, "output_tokens": 1},
        }})
        step.observe({"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_pw", "name": added_def["name"], "input": {},
        }})
        self.assertIn("toolu_pw", step.tool_ids)
        with self.assertRaises(ValueError):
            step.observe({"type": "content_block_start", "index": 1, "content_block": {
                "type": "tool_use", "id": "toolu_unknown", "name": "UndeclaredTool", "input": {},
            }})

        events = []
        class _DummyLock:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def notify_all(self):
                return None

        fake_actor = SimpleNamespace(
            cold_history=plan,
            changed=_DummyLock(),
            _observe=lambda _step, event: events.append(event),
            _publish=lambda _frames: None,
        )
        fake_direct = SimpleNamespace(
            actor=fake_actor,
            opening_usage=lambda: {"input_tokens": 1, "output_tokens": 1},
            close_pty_thinking=lambda _step: None,
        )
        proj = _Projection(fake_direct, SimpleNamespace(started=False, native_model=body["model"]), handle)
        proj.add({"kind": "tool", "index": 0, "id": "toolu_pw_proj", "name": added_def["name"]})
        self.assertTrue(any(
            ev.get("type") == "content_block_start" and ev["content_block"]["name"] == added_def["name"]
            for ev in events
        ))
        with self.assertRaises(ValueError):
            proj.add({"kind": "tool", "index": 1, "id": "toolu_bad", "name": "UndeclaredTool"})

        # 3. ignore 策略：剥离 system 行文本但保留 tool_addition 工具定义，且其 cache_control 仍计入 4 断点预算。
        overflow = deepcopy(body)
        overflow["tools"][0]["cache_control"] = marker
        ignore_plan = ColdHistory.from_cc(
            overflow, restoring_receipt=True, cache_ttl="1h", direct_options={}, ignore_system_prompt=True,
        )
        self.assertIsNotNone(ignore_plan)
        # 1 (tools) + 1 (assistant tool_use) + 1 (tool_addition) + 2 (auto system) = 5 > 4 -> 必须禁用内层自动缓存。
        self.assertTrue(ignore_plan.explicit_cache())
        ignore_handle = _Reserved(
            SimpleNamespace(direct=True, cold_history=ignore_plan), "new", None, {}, overflow, True, encode(overflow),
            reservation, input_observation=MessageInputObservation(),
        )
        system_rows = [row for row in ignore_handle.direct_options["messages"] if row["role"] == "system"]
        self.assertEqual(system_rows[0]["content"], [])
        self.assertEqual(system_rows[1]["content"], [addition_wrapped, addition_cached])

        # 4. 顶层 tools 为空、工具仅由 tool_addition 提供时，tool_choice=tool/any/auto 均可正常准入且不清空顶层声明。
        inline_only = deepcopy(body)
        inline_only["tools"] = []
        inline_only["messages"].extend([
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_click", "name": added_def["name"], "input": {"ref": "b1"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_click", "content": "clicked"},
                {"type": "text", "text": "继续检查结果"},
            ]},
        ])
        for choice in ({"type": "auto"}, {"type": "any"}, {"type": "tool", "name": added_def["name"]}):
            with self.subTest(tool_choice=choice):
                req = {**inline_only, "tool_choice": choice}
                opts = direct_model_options(req, native=True)
                p = ColdHistory.from_cc(req, cache_ttl="1h", direct_options=opts)
                self.assertIsNotNone(p)
                h = _Reserved(
                    SimpleNamespace(direct=True, cold_history=p), "new", None, {}, req, True, encode(req),
                    reservation, input_observation=MessageInputObservation(), direct_options=opts,
                )
                self.assertEqual(h.direct_options["tools"], [])
                if choice["type"] == "tool":
                    self.assertEqual(h.direct_options["tool_choice"], choice)
        # 顶层有 tools 时，tool_choice 指定 inline 工具不应误把顶层 tools 清空为 []。
        select_inline = {**body, "tool_choice": {"type": "tool", "name": added_def["name"]}}
        select_opts = direct_model_options(select_inline, native=True)
        select_plan = ColdHistory.from_cc(select_inline, restoring_receipt=True, cache_ttl="1h", direct_options=select_opts)
        self.assertIsNotNone(select_plan)
        select_handle = _Reserved(
            SimpleNamespace(direct=True, cold_history=select_plan), "new", None, {}, select_inline, True,
            encode(select_inline), reservation, input_observation=MessageInputObservation(), direct_options=select_opts,
        )
        self.assertEqual(select_handle.direct_options["tools"], body["tools"])

        # 5. 普通非 CC API 不放行 system 行 tool_addition；非法 tool_addition 与未知 system 块继续 fail-closed 拒绝。
        ordinary_with_addition = {
            "model": self.body["model"],
            "max_tokens": 128,
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "system", "content": [addition_wrapped]},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "next"},
            ],
        }
        self.assertIsNone(ColdHistory.from_request(ordinary_with_addition, direct_options={}))
        self.assertEqual(
            direct_input_rejection(ordinary_with_addition["messages"], native_cc=False),
            "direct_message_system_unsupported",
        )
        for bad_block in (
            {"type": "tool_addition"},
            {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": {"name": "", "input_schema": {}}}},
            {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": {"name": "x"}}},
            {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": added_def, "extra": 1}},
            {"type": "tool_addition", "tool": {"type": "other", "definition": added_def}},
            {"type": "tool_addition", "tool": direct_def, "cache_control": {"type": "invalid"}},
            {"type": "tool_addition", "tool": direct_def, "extra": True},
            {"type": "unknown_system_block", "data": "x"},
        ):
            with self.subTest(bad_block=bad_block):
                broken = deepcopy(body)
                broken["messages"][-1] = {"role": "system", "content": [bad_block]}
                self.assertIsNone(ColdHistory.from_cc(broken, restoring_receipt=True, cache_ttl="1h", direct_options={}))
                self.assertEqual(
                    direct_input_rejection(broken["messages"], native_cc=True),
                    "direct_message_system_unsupported",
                )



