"""在本地合成 Git 来源和临时签名身份上验证独立内核发布与历史发现合同。"""

import os
import shutil
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tui_kernel_release import PACKAGE, prepare_release, verify_release
from system_update_contract import REPOSITORY


class KernelReleaseTest(unittest.TestCase):
    """手动 CI 来源、不可变内核附件和回退来源选择。"""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "隔离验收")
        self.git("config", "user.email", "kernel-test@invalid.example")
        self.modules = self.repo / "images/account"
        self.modules.mkdir(parents=True)
        for name in ("tui_source.py", "tui_session.py", "tui_direct.py"):
            (self.modules / name).write_text("# 隔离测试运行件\n")
        self.git("add", "images/account")
        self.git("commit", "-qm", "初始隔离内核")
        self.old_source = self.git("rev-parse", "HEAD").strip()
        self.issuer = self.root / "issuer"
        shutil.copytree(self.repo, self.issuer)
        key = self.root / "isolated-test.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", key], check=True, capture_output=True)
        self.public = subprocess.check_output(["openssl", "pkey", "-in", key, "-pubout", "-outform", "DER"])[-32:].hex()
        self.env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "V3_PUBLISH_CONFIRMED": "true",
                    "GITHUB_REF": "refs/heads/flower2api", "GITHUB_REPOSITORY": REPOSITORY, "GITHUB_SHA": self.old_source,
                    "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/.github/workflows/v3-release.yml@refs/heads/flower2api",
                    "TUI_KERNEL_SOURCE_SHA": self.old_source, "GITHUB_RUN_ID": "12", "GITHUB_RUN_ATTEMPT": "1", "V3_NATIVE_RELEASE_PUBLIC_KEY": self.public,
                    "V3_NATIVE_RELEASE_PRIVATE_KEY": key.read_text()}
        self.enterContext(patch.dict(os.environ, self.env))

    def git(self, *args):
        """在隔离仓执行 Git。@param args Git 参数。@return 标准输出。"""
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True)

    def test_signed_history_and_clean_source(self):
        """旧与新版可分别发现与回验，同一提交只打包已登记源码。"""
        (self.modules / "tui_extra.py").write_text("本地额外文件")
        (self.modules / "tui_source.py").write_text("本地改动")
        first = self.root / "first"
        old = prepare_release(self.issuer, self.repo, first)
        self.assertEqual(old["source"], self.old_source)
        self.assertEqual(verify_release(first, self.public, "tui-kernel-12-1"), old)
        with ZipFile(first / PACKAGE) as archive:
            self.assertNotIn("tui_extra.py", archive.namelist())
            self.assertNotIn("本地改动".encode(), archive.read("tui_source.py"))
        self.git("add", "images/account/tui_source.py")
        self.git("commit", "-qm", "第二个隔离内核")
        with patch.dict(os.environ, {"TUI_KERNEL_SOURCE_SHA": self.git("rev-parse", "HEAD").strip(), "GITHUB_RUN_ID": "13"}):
            new = prepare_release(self.issuer, self.repo, self.root / "second")
        self.assertEqual(new["workflow_source"], self.old_source)
        self.assertNotEqual(new["workflow_source"], new["source"])
        self.assertNotEqual(new["manifest_sha256"], old["manifest_sha256"])
        self.assertEqual(verify_release(first, self.public, old["tag"]), old)
        with self.assertRaises(ValueError):
            verify_release(first, self.public, new["tag"])
        (first / PACKAGE).write_bytes((self.root / "second" / PACKAGE).read_bytes())
        with self.assertRaises(ValueError):
            verify_release(first, self.public, old["tag"])

    def test_publish_guard_and_node_public_key(self):
        """非发布来源、错误提交和异于节点信任的签发身份均不能产出附件。"""
        for name, change in {
            "签发提交": {"GITHUB_SHA": "f" * 40}, "来源提交": {"TUI_KERNEL_SOURCE_SHA":"e" * 40},
            "可变分支名": {"TUI_KERNEL_SOURCE_SHA":"tui-kernels"}, "其他事件": {"GITHUB_EVENT_NAME": "pull_request"},
            "其他分支": {"GITHUB_REF": "refs/heads/v3"},
            "其他签发入口": {"GITHUB_WORKFLOW_REF": self.env["GITHUB_WORKFLOW_REF"].replace("v3-release", "v3-build")},
            "缺少确认": {"V3_PUBLISH_CONFIRMED": "false"}, "其他仓库": {"GITHUB_REPOSITORY": "other/project"},
            "不匹配公钥": {"V3_NATIVE_RELEASE_PUBLIC_KEY": "a" * 64}, "缺少公钥": {"V3_NATIVE_RELEASE_PUBLIC_KEY": ""},
        }.items():
            output = self.root / "forbidden"
            with self.subTest(name=name), patch.dict(os.environ, change), self.assertRaises(ValueError):
                prepare_release(self.issuer, self.repo, output)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
