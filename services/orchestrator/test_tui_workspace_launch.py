"""核对账号进程启动前的工作区、原生历史和身份绑定。"""

from errno import ENOSPC
import json
from multiprocessing import get_context
import os
from pathlib import Path
from shutil import copytree
from stat import S_ISREG
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID, uuid4

from runtime_files import _exchange_files, _rename_without_replace, _write_text_at
from tui_workspace_launch import (
    IMPORT_BOUNDARY, HistoryReplay, WorkspaceLaunchObservation, _key, _project_history_dir,
    bound_upstream_session, launch_workspace_cli, publish_workspace_history, read_bound_history,
)


class BoundLaunchTests(TestCase):
    """用相同会话名覆盖跨用户交付与恢复时的错绑。"""

    def setUp(self):
        """建立私有账号卷和两名主体之一的绑定。@return 无。"""
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "tui-workspaces"
        self.base.mkdir(mode=0o700)
        self.source = (3, "环境", 8)
        self.client = r"\\files\开发组\代码 A"
        self.session = "同名会话"
        self.key = _key((self.source, self.session))
        self.cwd = self.base / _key((self.source, "project", self.client))
        self.cwd.mkdir(mode=0o700)
        self.record = self.base / (self.key + ".json")
        self.native = str(uuid4())
        self.record.write_text(
            json.dumps(
                {
                    "session_key": self.key,
                    "client_path": self.client,
                    "native_session_id": self.native,
                }
            )
        )
        self.record.chmod(0o600)
        self.who = dict(
            zip(("account_id", "environment_id", "principal_id"), self.source),
            session_id=self.session,
            reservation_id=str(uuid4()),
        )
        self.launch = {
            "version": 1,
            "work_dir": str(self.cwd),
            "binding_file": str(self.record),
            "native_session_id": self.native,
        }
        self.config = self.root / "config"
        self.history = (
            _project_history_dir(self.config, self.cwd)
            / (self.native + ".jsonl")
        )
        self.history.parent.mkdir(parents=True)

    def _start(
        self, *, resume=False, who=None, launch=None, prepare_history=None,
        recover_incomplete_history=False, observation=None,
    ):
        command = {
            "action": "send",
            "reservation_id": self.who["reservation_id"],
            "workspace": launch or self.launch,
        }
        return launch_workspace_cli(
            who or self.who,
            command,
            program=Path("/fixture/official"),
            arguments=[],
            config_dir=self.config,
            environment={},
            resume=resume,
            terminal_fd=0,
            storage=self.root,
            prepare_history=prepare_history,
            recover_incomplete_history=recover_incomplete_history,
            observation=observation,
        )

    def test_wrong_subject_session_and_workspace_never_reach_spawn(self):
        """逐项交换提交、用户、路径与 UUID 时保留原绑定。@return 无。"""
        with patch("tui_workspace_launch.Popen") as spawn:
            for field, value in (
                ("principal_id", 9),
                ("account_id", 4),
                ("environment_id", "别处"),
                ("session_id", "其他会话"),
                ("reservation_id", str(uuid4())),
            ):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self._start(who={**self.who, field: value})
            for field, value in (
                ("native_session_id", str(uuid4())),
                ("work_dir", str(self.root)),
                ("binding_file", str(self.root)),
            ):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self._start(launch={**self.launch, field: value})
            spawn.assert_not_called()

    def test_pool_runtime_identity_keeps_private_storage_and_rejects_mismatched_submit(self):
        """池 ID 只参与原生启动，错误提交及历史分支改号在 spawn 前被拒绝。@return 无。"""
        target = str(uuid4())
        pool = self.record.with_suffix(".pool.json")
        pool.write_text(json.dumps({"version": 1, "native_session_id": self.native,
                                    "upstream_session_id": target, "history_session_ids": [self.native, target]}))
        pool.chmod(0o600)
        self.assertEqual(bound_upstream_session(self.who, self.root), target)
        launch = {**self.launch, "upstream_session_id": target}
        with patch("tui_workspace_launch.Popen") as spawn:
            self._start(launch=launch)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", target])
            # 旧发送器的控制帧没有新增字段，宿主仍从可信伴随记录恢复原运行 ID。
            self._start(launch=self.launch, who={**self.who, "continuation_only": True})
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", target])
            spawn.reset_mock()
            with self.assertRaises(ValueError):
                self._start(launch={**launch, "upstream_session_id": str(uuid4())})
            with self.assertRaises(ValueError):
                self._start(launch=launch, prepare_history=lambda *_: str(uuid4()))
            spawn.assert_not_called()
        original = json.loads(self.record.read_text())
        self.assertEqual(original["native_session_id"], self.native)

    def test_uppercase_pool_binding_accepts_extensions_and_preserves_runtime_spelling(self):
        """大小写提交恢复旧运行 ID，旧控制帧写回时保留未知扩展。@return 无。"""
        target = "AB12CD34-EF56-4789-8ABC-0123DEF45678"
        side = self.record.with_suffix(".pool.json")
        record = {"version": 1, "native_session_id": self.native.upper(),
                  "upstream_session_id": target, "history_session_ids": [self.native.upper(), target, "旧记录", None],
                  "future": {"nested": [1, {"enabled": True}], "label": "扩展元数据"}}
        side.write_text(json.dumps(record))
        side.chmod(0o600)
        self.assertEqual(bound_upstream_session(self.who, self.root), target)
        launch = {**self.launch, "upstream_session_id": target.lower()}
        with patch("tui_workspace_launch.Popen") as spawn:
            self._start(launch=launch)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", target])
            self.history.parent.chmod(0o700)
            self.history.parent.parent.chmod(0o700)
            publish_workspace_history(self.config, self.cwd, target, lambda rows: False,
                lambda sid: json.dumps({"type": "user", "cwd": str(self.cwd), "sessionId": sid,
                                       "message": {"role": "user", "content": "私有历史"}}) + "\n",
                boundary="confirmed", fixed_session=True)
            self._start(launch=launch, resume=True, prepare_history=lambda *_: target.lower())
            expected = _project_history_dir(self.config, self.cwd) / (target + ".jsonl")
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(expected)])
            self._start()
        saved = json.loads(side.read_text())
        self.assertIsNone(saved["upstream_session_id"])
        self.assertEqual(saved["future"], record["future"])
        self.assertEqual(saved["history_session_ids"], record["history_session_ids"])
        with patch("tui_workspace_launch.Popen") as spawn:
            self._start()
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", self.native])

    def test_pool_extensions_keep_version_owner_and_binding_validation(self):
        """扩展字段兼容时仍拒绝已知核心字段的错误值与错误归属。@return 无。"""
        target = "AB12CD34-EF56-4789-8ABC-0123DEF45678"
        record = {"version": 1, "native_session_id": self.native,
                  "upstream_session_id": target, "history_session_ids": [self.native, target],
                  "future": {"anything": [False, None, {}]}}
        side = self.record.with_suffix(".pool.json")
        for field, value in (("version", 2), ("native_session_id", str(uuid4())),
                             ("upstream_session_id", True), ("upstream_session_id", "bad-uuid")):
            with self.subTest(field=field, value=value):
                side.write_text(json.dumps({**record, field: value}))
                side.chmod(0o600)
                with self.assertRaises(ValueError):
                    bound_upstream_session(self.who, self.root)

    def test_bad_old_history_allows_current_launch(self):
        """当前绑定独立核对，坏旧条目兼容启动，解绑保留可信旧 ID。@return 无。"""
        side = self.record.with_suffix(".pool.json")
        for target in (None, "AB12CD34-EF56-4789-8ABC-0123DEF45678"):
            with self.subTest(target=target):
                record = {"version": 1, "native_session_id": self.native,
                          "upstream_session_id": target,
                          "history_session_ids": [None, 17, {"old": True}, "坏旧条目"]}
                side.write_text(json.dumps(record))
                side.chmod(0o600)
                launch = {**self.launch, "upstream_session_id": target} if target else self.launch
                with patch("tui_workspace_launch.Popen") as spawn:
                    self.assertEqual(bound_upstream_session(self.who, self.root), target)
                    self._start(launch=launch)
                    self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", target or self.native])
                if target is not None:
                    with patch("tui_workspace_launch.Popen"):
                        self._start()
                    saved = json.loads(side.read_text())
                    self.assertIsNone(saved["upstream_session_id"])
                    self.assertEqual(saved["history_session_ids"], [*record["history_session_ids"], target])
                    with patch("tui_workspace_launch.Popen"):
                        self._start()

    def test_missing_or_malformed_pool_history_preserves_current_binding(self):
        """缺失或非数组旧档索引仍可读取当前身份，关闭池可继续普通启动。@return 无。"""
        side = self.record.with_suffix(".pool.json")
        target = str(uuid4())
        launch = {**self.launch, "upstream_session_id": target}
        for history in ({}, {"history_session_ids": None}, {"history_session_ids": {"old": True}}):
            with self.subTest(history=history):
                record = {"version": 1, "native_session_id": self.native, "upstream_session_id": target, **history}
                side.write_text(json.dumps(record))
                side.chmod(0o600)
                with patch("tui_workspace_launch.Popen") as spawn:
                    self.assertEqual(bound_upstream_session(self.who, self.root), target)
                    self._start(launch=launch)
                    self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", target])
                    self._start()
                    self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", self.native])
                saved = json.loads(side.read_text())
                self.assertIsNone(saved["upstream_session_id"])
                self.assertEqual(saved["history_session_ids"], [target])

    def test_current_history_still_requires_its_bound_session_and_work_directory(self):
        """有效当前档案可恢复，错会话、错目录和异常权限各自退出来源核对。@return 无。"""
        target = str(uuid4()).upper()
        side = self.record.with_suffix(".pool.json")
        side.write_text(json.dumps({"version": 1, "native_session_id": self.native,
                                   "upstream_session_id": target, "history_session_ids": [None, "坏旧条目"]}))
        side.chmod(0o600)
        config = self.root / "tui-sessions" / self.native / "home" / ".claude"
        config.mkdir(mode=0o700, parents=True)
        row = {"type": "user", "cwd": str(self.cwd), "sessionId": target,
               "message": {"role": "user", "content": "本会话历史"}}
        publish_workspace_history(config, self.cwd, target, lambda _: False,
                                  lambda _: json.dumps(row) + "\n", boundary="confirmed", fixed_session=True)
        read = lambda rows: [item["message"]["content"] for item in rows]
        self.assertEqual(list(read_bound_history(self.who, self.root, read)), [["本会话历史"]])
        active = _project_history_dir(config, self.cwd) / (target + ".jsonl")
        for key, value in (("sessionId", str(uuid4())), ("cwd", str(self.root))):
            active.write_text(json.dumps({**row, key: value}) + "\n")
            self.assertEqual(list(read_bound_history(self.who, self.root, read)), [])
        active.write_text(json.dumps(row) + "\n")
        active.chmod(0o666)
        self.assertEqual(list(read_bound_history(self.who, self.root, read)), [])

    def test_legacy_cold_import_inherits_pool_identity_from_host(self):
        """旧内核沿原函数签名导入时，由兼容宿主固定 UUID 并归档历史分叉。@return 无。"""
        self.history.parent.chmod(0o700)
        self.history.parent.parent.chmod(0o700)
        target = str(uuid4())
        side = self.record.with_suffix(".pool.json")
        side.write_text(json.dumps({"version": 1, "native_session_id": self.native,
                                   "upstream_session_id": target, "history_session_ids": [self.native, target]}))
        side.chmod(0o600)
        self.who["continuation_only"] = True

        def legacy_import(config, work, session):
            return publish_workspace_history(config, work, session, lambda rows: False,
                lambda sid: json.dumps({"type": "user", "cwd": str(work), "sessionId": sid,
                                       "message": {"role": "user", "content": "旧版确认历史"}}) + "\n",
                boundary="legacy-confirmed")

        with patch("tui_workspace_launch.Popen") as spawn:
            self._start(launch=self.launch, prepare_history=legacy_import, resume=True)
            expected = _project_history_dir(self.config, self.cwd) / (target + ".jsonl")
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(expected)])
            self._start(launch=self.launch, prepare_history=legacy_import, resume=True)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(expected)])
            self.assertEqual(len(list(expected.parent.glob("pool-*.jsonl"))), 1)

    def test_legacy_sender_new_actor_releases_old_pool_identity_and_keeps_history_sources(self):
        """旧发送器新建普通 actor 时恢复目录号，历次可信历史仍可读取。@return 无。"""
        target = str(uuid4())
        side = self.record.with_suffix(".pool.json")
        side.write_text(json.dumps({"version": 1, "native_session_id": self.native,
                                   "upstream_session_id": target, "history_session_ids": [self.native, target]}))
        side.chmod(0o600)
        with patch("tui_workspace_launch.Popen") as spawn:
            with self.assertRaises(ValueError):
                self._start(launch={**self.launch, "work_dir": str(self.root)})
            self.assertEqual(bound_upstream_session(self.who, self.root), target)
            self._start()
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", self.native])
        self.assertIsNone(bound_upstream_session(self.who, self.root))
        self.assertEqual(json.loads(side.read_text())["history_session_ids"], [self.native, target])

    def _fixed_history_pool(self):
        target = str(uuid4()).upper()
        pool = self.record.with_suffix(".pool.json")
        pool.write_text(json.dumps({"version": 1, "native_session_id": self.native,
                                    "upstream_session_id": target, "history_session_ids": [self.native, target, None]}))
        pool.chmod(0o600)
        self.config = self.root / "tui-sessions" / self.native / "home" / ".claude"
        self.config.mkdir(mode=0o700, parents=True)
        launch = {**self.launch, "upstream_session_id": target.lower()}
        active = _project_history_dir(self.config, self.cwd) / (target + ".jsonl")
        return launch, active, pool

    @staticmethod
    def _read_history_text(rows):
        return [row["message"]["content"] for row in rows]

    def _import_history(self, text, observation=None):
        def publish(config, work, sid):
            history = {"type": "user", "cwd": str(work), "sessionId": sid,
                       "message": {"role": "user", "content": text}}
            return publish_workspace_history(config, work, sid, lambda rows: self._read_history_text(rows) == [text],
                                             lambda _: [json.dumps(history), "\n"], boundary=text,
                                             observation=observation)
        return publish

    def test_pool_fixed_history_preserves_old_branch_and_exposes_each_owned_archive(self):
        """故障后恢复原主档，重试后两份历史各归原绑定。@return 无。"""
        launch, active, pool = self._fixed_history_pool()
        binding_bytes = (self.record.read_bytes(), pool.read_bytes())
        read = self._read_history_text

        def fail_file_sync(descriptor):
            if S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError(ENOSPC, "合成新档写入失败")
            return sync(descriptor)

        sync = os.fsync
        with patch("tui_workspace_launch.Popen") as spawn:
            self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 A"))
            before = active.read_bytes()
            original_inode = active.stat().st_ino
            for operation, fault in (
                ("写入", patch.object(os, "fsync", side_effect=fail_file_sync)),
                ("交换", patch("tui_workspace_launch._exchange_files",
                              side_effect=OSError(ENOSPC, "合成主档交换失败"))),
            ):
                with self.subTest(operation=operation):
                    spawn.reset_mock()
                    observation = WorkspaceLaunchObservation()
                    with fault, self.assertRaises(OSError) as error:
                        self._start(launch=launch, resume=True,
                                    prepare_history=self._import_history("历史 B", observation))
                    self.assertEqual(error.exception.errno, ENOSPC)
                    self.assertFalse(observation.history_published)
                    spawn.assert_not_called()
                    self._start(launch=launch, resume=True, observation=observation)
                    self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(active)])
                    self.assertEqual(observation.origin, "disk_resume")
                    self.assertEqual(active.read_bytes(), before)
                    self.assertEqual(active.stat().st_ino, original_inode)
                    self.assertEqual({path.name for path in active.parent.iterdir()}, {active.name})
                    self.assertEqual(list(read_bound_history(self.who, self.root, read)), [["历史 A"]])

            observation = WorkspaceLaunchObservation()
            self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 B", observation),
                        observation=observation)
            self.assertEqual(observation.origin, "external_import")
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(active)])
            (archive,) = active.parent.glob("pool-*.jsonl")
            self.assertEqual(archive.read_bytes(), before)
            self.assertEqual(archive.stat().st_ino, original_inode)
            self.assertEqual(json.loads(active.read_bytes())["sessionId"], active.stem)
            self.assertCountEqual(list(read_bound_history(self.who, self.root, read)), [["历史 A"], ["历史 B"]])

            observation = WorkspaceLaunchObservation()
            self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 B", observation),
                        observation=observation)
            self.assertFalse(observation.history_published)
            self.assertEqual(observation.origin, "disk_resume")
            self.assertEqual({path.name for path in active.parent.iterdir()}, {active.name, archive.name})
            with self.assertRaises(ValueError):
                self._start(launch=launch, resume=True, who={**self.who, "principal_id": 9})
        self.assertEqual(list(read_bound_history({**self.who, "principal_id": 9}, self.root, read)), [])
        self.assertEqual((self.record.read_bytes(), pool.read_bytes()), binding_bytes)

    def test_pool_fixed_history_reuses_same_id_while_archive_rename_fails(self):
        """归档改名失败时，两份已落盘的历史可读，同一输入可恢复。@return 无。"""
        launch, active, pool = self._fixed_history_pool()
        binding_bytes = pool.read_bytes()
        read = self._read_history_text
        with patch("tui_workspace_launch.Popen") as spawn:
            self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 A"))
            before = active.read_bytes()
            observation = WorkspaceLaunchObservation()
            with patch("tui_workspace_launch._rename_without_replace",
                       side_effect=OSError(ENOSPC, "合成归档改名失败")):
                self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 B", observation),
                            observation=observation)
                self.assertEqual(observation.origin, "external_import")
                (pending,) = active.parent.glob("*.swap-*")
                self.assertEqual(pending.read_bytes(), before)
                self.assertCountEqual(list(read_bound_history(self.who, self.root, read)), [["历史 A"], ["历史 B"]])
                self._start(launch=launch, resume=True)
                self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(active)])
                self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 B"))

            with patch.object(os, "fsync", side_effect=OSError(ENOSPC, "合成归档目录同步失败")):
                self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 B"))
                self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(active)])
            self.assertEqual({path.name for path in active.parent.iterdir()}, {active.name, pending.name})

            observation = WorkspaceLaunchObservation()
            self._start(launch=launch, resume=True, prepare_history=self._import_history("历史 B", observation),
                        observation=observation)
            self.assertEqual(observation.origin, "disk_resume")
            (archive,) = active.parent.glob("pool-*.jsonl")
            self.assertEqual(archive.read_bytes(), before)
            self.assertEqual(set(active.parent.iterdir()), {active, archive})
            self.assertEqual(pool.read_bytes(), binding_bytes)

    def test_pool_fixed_history_recovers_at_each_process_interruption(self):
        """中断及文件级恢复后可读取主档，重试补齐一次归档。@return 无。"""
        launch, active, _ = self._fixed_history_pool()
        history = ["历史 0"]
        crash = 87

        def partial_write(directory, name, _, mode):
            def fragments():
                yield " " * 16384 + "{"
                os._exit(crash)
            _write_text_at(directory, name, fragments(), mode)

        def stop_after(operation):
            def invoke(*args):
                operation(*args)
                os._exit(crash)
            return invoke

        def stop_before(*_):
            os._exit(crash)

        with patch("tui_workspace_launch.Popen") as spawn:
            self._start(launch=launch, resume=True, prepare_history=self._import_history(history[-1]))
            for index, (stage, fault, exchanged) in enumerate((
                ("写入中", patch("tui_workspace_launch._write_text_at", side_effect=partial_write), False),
                ("交换前", patch("tui_workspace_launch._exchange_files", side_effect=stop_before), False),
                ("交换后", patch("tui_workspace_launch._exchange_files", side_effect=stop_after(_exchange_files)), True),
                ("归档后", patch("tui_workspace_launch._rename_without_replace",
                                side_effect=stop_after(_rename_without_replace)), True),
            ), 1):
                with self.subTest(stage=stage):
                    current = f"历史 {index}"
                    def attempt():
                        with fault:
                            self._start(launch=launch, resume=True, prepare_history=self._import_history(current))

                    process = get_context("fork").Process(target=attempt)
                    process.start()
                    try:
                        process.join(5)
                        self.assertEqual(process.exitcode, crash)
                    finally:
                        if process.is_alive():
                            process.kill()
                            process.join()
                        process.close()

                    self._start(launch=launch, resume=True)
                    self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(active)])
                    self.assertEqual(json.loads(active.read_bytes())["message"]["content"],
                                     current if exchanged else history[-1])
                    visible = [*history, current] if exchanged else history
                    self.assertCountEqual(list(read_bound_history(self.who, self.root, self._read_history_text)),
                                          [[text] for text in visible])

                    # 备份按文件复制，两个目录内的内容一致，实际 inode 不同。
                    inode = active.stat().st_ino
                    previous_volume = self.config.with_name(f"前卷-{index}")
                    self.config.rename(previous_volume)
                    copytree(previous_volume, self.config, symlinks=True)
                    self.assertNotEqual(active.stat().st_ino, inode)
                    self.assertCountEqual(list(read_bound_history(self.who, self.root, self._read_history_text)),
                                          [[text] for text in visible])

                    observation = WorkspaceLaunchObservation()
                    self._start(launch=launch, resume=True, prepare_history=self._import_history(current, observation),
                                observation=observation)
                    self.assertEqual(observation.origin, "disk_resume" if exchanged else "external_import")
                    history.append(current)
                    archives = list(active.parent.glob("pool-*.jsonl"))
                    self.assertEqual(len(archives), index)
                    self.assertEqual(set(active.parent.iterdir()), {active, *archives})
                    self.assertCountEqual(list(read_bound_history(self.who, self.root, self._read_history_text)),
                                          [[text] for text in history])

    def test_read_history_uses_the_original_binding_to_verify_branches(self):
        """同项目的相邻会话分叉仍由各自绑定确定。@return 无。"""
        boundary = "a" * 64

        def config(native):
            return self.root / "tui-sessions" / native / "home" / ".claude"

        def publish(native):
            return publish_workspace_history(
                config(native), self.cwd, native, lambda _: False,
                lambda selected: json.dumps({
                    "type": "user", "sessionId": selected, "cwd": str(self.cwd), IMPORT_BOUNDARY: boundary,
                }) + "\n", boundary=boundary,
            )

        self.assertEqual(publish(self.native), self.native)
        own_branches = (publish(self.native), publish(self.native))
        neighbor = str(uuid4())
        who = {**self.who, "session_id": "相邻会话"}
        key = _key((self.source, who["session_id"]))
        record = self.base / (key + ".json")
        record.write_text(json.dumps({
            "session_key": key, "client_path": self.client, "native_session_id": neighbor,
        }))
        record.chmod(0o600)
        self.assertEqual(publish(neighbor), neighbor)
        neighbor_branch = publish(neighbor)
        name = neighbor_branch + ".jsonl"
        moved = _project_history_dir(config(self.native), self.cwd) / name
        moved.write_bytes((_project_history_dir(config(neighbor), self.cwd) / name).read_bytes())
        moved.chmod(0o600)

        def read(rows):
            return [row["sessionId"] for row in rows]

        self.assertCountEqual(list(read_bound_history(self.who, self.root, read)),
                              [[self.native], *([item] for item in own_branches)])
        self.assertCountEqual(list(read_bound_history(who, self.root, read)), [[neighbor], [neighbor_branch]])

    def test_resume_checks_stored_main_chain_and_missing_history(self):
        """缺失、空白或属于别处的原生记录不能恢复。@return 无。"""
        with patch("tui_workspace_launch.Popen") as spawn:
            with self.assertRaises(FileNotFoundError):
                self._start(resume=True)
            for records in (
                [],
                [
                    {
                        "type": "assistant",
                        "cwd": str(self.cwd),
                        "sessionId": str(uuid4()),
                    }
                ],
                [{"type": "user", "cwd": "/other", "sessionId": self.native}],
            ):
                self.history.write_text("".join(json.dumps(x) + "\n" for x in records))
                self.history.chmod(0o600)
                with self.assertRaises(ValueError):
                    self._start(resume=True)
            spawn.assert_not_called()
            self.history.write_text(
                json.dumps(
                    {"type": "user", "cwd": str(self.cwd), "sessionId": self.native}
                )
            )
            self._start(resume=True)
            self.assertIn("--resume", spawn.call_args.args[0])
            self.assertNotIn("--session-id", spawn.call_args.args[0])

    def test_run_uses_opened_local_directory_and_preserves_client_path(self):
        """真实启动参数中的目录来自账号卷，远程 UNC 原文只作描述。@return 无。"""

        def capture(argv, *, cwd, **kwargs):
            self.assertTrue(Path(cwd).samefile(self.cwd))
            self.assertNotIn(self.client, argv)
            self.assertEqual(argv[-2:], ["--session-id", self.native])
            self.assertEqual(kwargs["env"]["CLAUDE_CONFIG_DIR"], str(self.config))

        with patch("tui_workspace_launch.Popen", side_effect=capture):
            self._start()
        self.assertEqual(
            json.loads(self.record.read_text())["client_path"], self.client
        )
        self.record.unlink()
        self.record.symlink_to(self.history)
        with self.assertRaises(OSError):
            self._start()

    def test_auto_resume_only_when_the_bound_history_exists(self):
        """普通对话结束后重开时恢复原记录，损坏或跨项目的同名历史须报错。@return 无。"""
        with patch("tui_workspace_launch.Popen") as spawn:
            first = WorkspaceLaunchObservation()
            self._start(resume=None, observation=first)
            self.assertEqual(first.origin, "new_session")
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", self.native])
            row = {"type": "assistant", "cwd": str(self.cwd), "sessionId": self.native}
            self.history.write_text(json.dumps(row))
            self.history.chmod(0o600)
            reopened = WorkspaceLaunchObservation()
            self._start(resume=None, observation=reopened)
            self.assertEqual(reopened.origin, "disk_resume")
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(self.history)])
            self.history.write_text(json.dumps({**row, "cwd": "/other"}))
            rejected = WorkspaceLaunchObservation()
            with self.assertRaises(ValueError):
                self._start(resume=None, observation=rejected)
            self.assertIsNone(rejected.origin)
            self.history.unlink()
            self.history.symlink_to(self.record)
            with self.assertRaises(OSError):
                self._start(resume=None)
            self.assertEqual(spawn.call_count, 2)

    def test_legacy_receipt_reopens_without_consuming_metadata_only_archive(self):
        """仅经核对的旧回执可跳过未写主轮的原档。@return 无。"""
        snapshot = b'{"type":"permission-mode","permissionMode":"dontAsk"}\n'
        self.history.write_bytes(snapshot)
        self.history.chmod(0o600)
        binding = self.record.read_bytes()
        with patch("tui_workspace_launch.Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "缺少原生主轮"):
                self._start(resume=None)
            with self.assertRaisesRegex(ValueError, "缺少原生主轮"):
                self._start(resume=True, recover_incomplete_history=True)
            with self.assertRaisesRegex(ValueError, "缺少原生主轮"):
                self._start(resume=None, prepare_history=lambda *_: self.native, recover_incomplete_history=True)
            spawn.assert_not_called()

            self._start(resume=None, recover_incomplete_history=True)
            option, session = spawn.call_args.args[0][-2:]
            self.assertEqual((option, UUID(session).version), ("--session-id", 4))
            self.assertNotEqual(session, self.native)
            self.assertEqual(self.history.read_bytes(), snapshot)
            self.assertEqual(self.record.read_bytes(), binding)

            row = {"type": "assistant", "cwd": str(self.cwd), "sessionId": self.native}
            self.history.write_text(json.dumps(row))
            self._start(resume=None, recover_incomplete_history=True)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(self.history)])
            for invalid in (b"{", json.dumps({**row, "cwd": "/other"}).encode()):
                self.history.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    self._start(resume=None, recover_incomplete_history=True)
            self.history.write_bytes(snapshot)
            self.history.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "归属或权限"):
                self._start(resume=None, recover_incomplete_history=True)
            self.assertEqual(spawn.call_count, 2)

    def test_import_returns_bound_session_for_standard_restart(self):
        """首次发布和再次启动均使用经过归属校验的原生记录。@return 无。"""
        # 真实账号进程继承 0077 umask，历史项目目录须为当前服务私有。
        self.history.parent.chmod(0o700)
        self.history.parent.parent.chmod(0o700)

        def prepare(config, work, native_id):
            self.assertEqual(native_id, self.native)
            return publish_workspace_history(config, work, native_id, lambda rows: bool(list(rows)), lambda sid: json.dumps(
                {"type": "user", "cwd": str(work), "sessionId": sid, "message": {"role": "user", "content": "合成历史"}}
            ) + "\n", boundary="fixture-boundary", observation=observation)

        with patch("tui_workspace_launch.Popen") as spawn:
            observation = WorkspaceLaunchObservation()
            self._start(prepare_history=prepare, resume=None, observation=observation)
            self.assertEqual(observation.origin, "external_import")
            snapshot = self.history.read_bytes()
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(self.history)])
            self.who = {**self.who, "reservation_id": str(uuid4())}
            self._start(resume=True)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(self.history)])
            observation = WorkspaceLaunchObservation()
            self._start(prepare_history=prepare, resume=None, observation=observation)
            self.assertEqual(observation.origin, "disk_resume")
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(self.history)])
            self._start(resume=None)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(self.history)])
            self.assertEqual(spawn.call_count, 4)
            self.assertEqual(list(self.history.parent.iterdir()), [self.history])
            self.assertEqual(self.history.read_bytes(), snapshot)

    def test_prepared_session_checks_fork_history_before_launch(self):
        """回调选中的分支执行与绑定历史一致的校验。@return 无。"""
        fork_id = str(uuid4())
        fork = self.history.with_name(fork_id + ".jsonl")
        row = {"type": "user", "cwd": str(self.cwd), "sessionId": fork_id}

        def prepare(config, work, native_id):
            self.assertEqual((config, work, native_id), (self.config, self.cwd, self.native))
            return fork_id

        with patch("tui_workspace_launch.Popen") as spawn:
            with self.assertRaises(FileNotFoundError):
                self._start(prepare_history=prepare, resume=None)
            for invalid in ({**row, "cwd": "/other"}, {**row, "sessionId": self.native}):
                fork.write_text(json.dumps(invalid))
                fork.chmod(0o600)
                for resume in (None, False):
                    with self.subTest(row=invalid, resume=resume), self.assertRaisesRegex(ValueError, "工作区不匹配"):
                        self._start(prepare_history=prepare, resume=resume)
            fork.write_text(json.dumps(row))
            fork.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "归属或权限"):
                self._start(prepare_history=prepare, resume=None)
            fork.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "已有历史记录"):
                self._start(prepare_history=prepare, resume=False)
            spawn.assert_not_called()

            self._start(prepare_history=prepare, resume=None)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(fork)])
            fork.unlink()
            self._start(prepare_history=prepare, resume=False)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--session-id", fork_id])

    def test_replay_checks_both_the_archive_and_private_prefix(self):
        """临时前缀与账号档案均通过原生会话归属检查。@return 无。"""
        fork_id = str(uuid4())
        archive = self.history.with_name(fork_id + ".jsonl")
        replay_dir = self.config / "history-replay-fixture"
        replay_dir.mkdir(mode=0o700)
        prefix = replay_dir / archive.name
        row = {"type": "user", "cwd": str(self.cwd), "sessionId": fork_id}
        prefix.write_text(json.dumps(row))
        prefix.chmod(0o600)

        def prepare(config, work, native_id):
            return HistoryReplay(fork_id, prefix)

        with patch("tui_workspace_launch.Popen") as spawn:
            with self.assertRaises(FileNotFoundError):
                self._start(prepare_history=prepare, resume=True)
            archive.write_text(json.dumps(row))
            archive.chmod(0o600)
            prefix.write_text(json.dumps({**row, "sessionId": self.native}))
            with self.assertRaisesRegex(ValueError, "工作区不匹配"):
                self._start(prepare_history=prepare, resume=True)
            prefix.write_text(json.dumps(row))
            replay_dir.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "目录的归属或权限"):
                self._start(prepare_history=prepare, resume=True)
            replay_dir.chmod(0o700)
            spawn.assert_not_called()
            self._start(prepare_history=prepare, resume=True)
            self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", str(prefix)])
