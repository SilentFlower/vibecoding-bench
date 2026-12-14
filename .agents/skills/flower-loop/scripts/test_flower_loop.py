"""离线验证 Codex 启动和签名交接。所有外部终端均由测试替身接管。"""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from unittest import TestCase
from unittest.mock import patch

import launch_flower_loop as launcher
from platform_version import read_version, signed_changes
from system_release import create_index, create_release
from test_system_migrations import evidence_for
import test_system_release
import verify_release


class LauncherTests(TestCase):
    """核对四个子角色和单主控入口。"""

    def test_role_files_match_the_launcher(self) -> None:
        """核对启动器可选业务角色和项目原生角色。@return 无。"""
        folder = launcher.REPO_DIR / ".codex/agents"
        roles = {f"agent-{role}" for role in launcher.ROLES if role not in ("flower", "patrol")}
        self.assertEqual(roles, {"agent-cc", "agent-cc-find", "agent-agy", "agent-agy-find"})
        for role in roles:
            config = tomllib.loads((folder / f"{role}.toml").read_text(encoding="utf-8"))
            self.assertEqual(config["name"], role)
            self.assertTrue(config["description"].strip())
            self.assertTrue(config["developer_instructions"].strip())

    def test_print_and_direct_use_one_literal_prompt(self) -> None:
        """在含空格路径由真实 shell 和直接执行分别把参数传给替身。@return 无。"""
        with TemporaryDirectory(prefix="花环 启动 ") as folder:
            root = Path(folder)
            script = root / ".agents/skills/flower-loop/scripts/launch_flower_loop.py"
            script.parent.mkdir(parents=True)
            shutil.copyfile(launcher.__file__, script)
            fake = root / "codex"
            fake.write_text("#!/bin/sh\nprintf '%s\\0' \"$@\"\n", encoding="utf-8")
            fake.chmod(0o700)
            env = {"PATH": folder, "flower": "错误展开"}
            cmd = [sys.executable, "-B", str(script)]
            # print 默认只返回可粘贴的命令。执行该命令和直接启动必须交付完全相同的字节。
            printed = subprocess.check_output(cmd, env=env, text=True)
            self.assertEqual(shlex.split(printed), ["codex", "--cd", folder, "$flower-loop flower"])
            request = "查 '会话' 和 $HOME\n原样保留 ; 以及 $(echo 测试)"
            cmd.extend(["--role", "agy-find", "--request", request, "--model", "测试模型", "--effort", "high"])
            printed = subprocess.check_output(cmd, env=env, text=True)
            shell = subprocess.check_output(["/bin/sh", "-c", printed], env=env)
            direct = subprocess.check_output([*cmd, "--mode", "single"], env=env)
            self.assertEqual(shell, direct)
            self.assertEqual(direct.decode().split("\0"), [
                "--cd", folder, "--model", "测试模型", "--config", 'model_reasoning_effort="high"',
                "$flower-loop agy-find " + request, "",
            ])

    def test_terminal_modes_keep_the_same_command(self) -> None:
        """核对终端命令只发一个主控，并继承当前 WSL 发行版。@return 无。"""
        options = ["--role", "patrol", "--request", "只查 'CC' 和 $AGY"]
        expected = ["exec", "codex", "--cd", str(launcher.REPO_DIR), "$flower-loop patrol " + options[-1]]
        with patch("subprocess.run") as run, redirect_stdout(StringIO()):
            run.return_value.returncode = 0
            self.assertEqual(launcher.main(["--mode", "tmux", *options]), 0)
            run.assert_called_once()
            self.assertEqual(shlex.split(run.call_args.args[0][-1]), expected)
            run.return_value.returncode = 1
            self.assertEqual(launcher.main(["--mode", "tmux", *options]), 1)
        with patch.dict(os.environ, WSL_DISTRO_NAME="测试系统"), patch("shutil.which", return_value="wt.exe"), \
                patch("subprocess.Popen") as start, redirect_stdout(StringIO()):
            self.assertEqual(launcher.main(["--mode", "wt", *options]), 0)
            start.assert_called_once()
            command = start.call_args.args[0]
            self.assertEqual(command.count("new-tab"), 1)
            self.assertEqual(command[command.index("-d") + 1], "测试系统")
            self.assertEqual(shlex.split(command[-1]), expected)

    def test_missing_terminal_returns_failure(self) -> None:
        """验证缺少入口时返回失败和可执行的提示。@return 无。"""
        with patch("shutil.which", return_value=None), redirect_stderr(StringIO()) as error:
            self.assertEqual(launcher.main(["--mode", "wt"]), 1)
            self.assertIn("--mode single", error.getvalue())
        with patch("os.execvp", side_effect=FileNotFoundError("codex")), redirect_stderr(StringIO()) as error:
            self.assertEqual(launcher.main(["--mode", "single"]), 1)
            self.assertIn("codex", error.getvalue())


class ReleaseTests(TestCase):
    """使用项目真实发行合同与临时 Ed25519 密钥核验本地材料。"""

    def setUp(self) -> None:
        """生成与正式发布相同结构的迁移版材料。@return 无。"""
        fixture = test_system_release.SystemReleaseTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        proof = fixture.root / "proof.json"
        old = (fixture.output / "system-release.json").read_bytes()
        proof.write_text(json.dumps(evidence_for(fixture, fixture.release, old)), encoding="utf-8")
        self.folder = fixture.root / "材料 目录"
        metadata = fixture.root / "platform-release.json"
        metadata.write_text(json.dumps({"schema_version": 1, "version": "v2.0.0", "changes": "恢复合法续问"}))
        release = create_release(fixture.manifest, fixture.policy, self.folder, fixture.key, [11, 1],
                                 signed_changes(read_version(metadata)), migration_evidence=proof)
        create_index(self.folder / "system-release.json", None, self.folder / "index.json", fixture.key)
        shutil.copyfile(metadata, self.folder / metadata.name)
        self.key = fixture.public
        self.revision = fixture.build["parent_revision"]
        self.tag = release["release"]

    def test_verified_twice_without_mutation(self) -> None:
        """同批材料可以重复核验，目录中的字节保持一致。@return 无。"""
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        with patch.dict(os.environ, V3_SYSTEM_RELEASE_PUBLIC_KEY=self.key), redirect_stdout(StringIO()) as output:
            for _ in range(2):
                self.assertEqual(verify_release.main([
                    "--directory", str(self.folder), "--tag", self.tag, "--revision", self.revision,
                ]), 0)
        self.assertIn("v2.0.0", output.getvalue())
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.folder.iterdir()})

    def test_different_release_or_revision(self) -> None:
        """目录中无目标批次或镜像来源漂移时不能报告成功。@return 无。"""
        with self.assertRaisesRegex(ValueError, "目标批次"):
            verify_release.verify_release(self.folder, self.key, "system-ci-123-2", self.revision)
        with self.assertRaisesRegex(ValueError, "源码"):
            verify_release.verify_release(self.folder, self.key, self.tag, "b" * 40)
        metadata = self.folder / "platform-release.json"
        metadata.write_bytes(metadata.read_bytes().replace(b"v2.0.0", b"v2.0.1"))
        with self.assertRaisesRegex(ValueError, "版本"):
            verify_release.verify_release(self.folder, self.key, self.tag, self.revision)

    def test_signed_evidence_tampering(self) -> None:
        """分别改动目录、签名、清单和每个小附件，检验真实验签和摘要绑定。@return 无。"""
        for name in ("index.json", "index.sig", "system-release.json", "system-release.sig",
                     "v3.json", "database-migrations.json", "database-compatibility.json"):
            path = self.folder / name
            raw = path.read_bytes()
            with self.subTest(name=name):
                path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
                with self.assertRaises(ValueError):
                    verify_release.verify_release(self.folder, self.key, self.tag, self.revision)
                path.write_bytes(raw)
