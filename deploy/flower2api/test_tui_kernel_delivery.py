"""隔离签发身份下核对节点入库、已有选择、并发重试和只读账号进程。"""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from build_tui_kernel import build
from package_tui_kernel import package_kernel
import tui_kernel_catalog as catalog
import tui_kernel_delivery as delivery


@unittest.skipUnless(os.getuid() == 0, "运行目录强制归属 root，账号读回使用独立 uid 1001")
class KernelDeliveryTest(unittest.TestCase):
    """实际 Ed25519 隔离身份与持久节点目录的签发和入库合同。"""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.node = self.root / "node"
        self.node.mkdir(mode=0o755)
        self.node.chmod(0o755)
        self.source = self.root / "source"
        self.modules = self.source / "images/account"
        self.modules.mkdir(parents=True)
        for name in ("tui_source.py", "tui_session.py", "tui_direct.py", "tui-mod/.claude-plugin/plugin.json"):
            path = self.modules / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        self.key = self.root / "isolated-test.pem"
        self.public = self.make_key(self.key)
        self.enterContext(patch.dict(os.environ, {"V3_NATIVE_RELEASE_PUBLIC_KEY": self.public}))
        self.enterContext(patch.object(catalog, "ROOT", self.node))
        self.old = self.make_package("old")
        self.new = self.make_package("new")

    @staticmethod
    def make_key(path):
        """产生临时测试身份。@param path 临时密钥路径。@return 小写公钥。"""
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", path], check=True, capture_output=True)
        return subprocess.check_output(["openssl", "pkey", "-in", path, "-pubout", "-outform", "DER"])[-32:].hex()

    def make_package(self, value):
        """冻结并签发一个测试版本。@param value 版本内容。@return 包和摘要。"""
        (self.modules / "tui_session.py").write_text(value)
        path = self.root / (value + ".zip")
        expected = package_kernel(self.source, self.key, path)
        return path.read_bytes(), expected

    @staticmethod
    def rewrite(entries):
        """编码对照包。@param entries 条目及内容。@return ZIP。"""
        result = BytesIO()
        with ZipFile(result, "w") as archive:
            for name, raw in entries.items():
                archive.writestr(name, raw)
        return result.getvalue()

    def test_reproducible_signed_packages_and_legacy_catalog(self):
        """旧目录升级、签发重放和选择修订各自独立。"""
        raw, old = self.old
        (self.modules / "tui_session.py").write_text("old")
        self.assertEqual(build(self.source, self.node / "bundles"), old)
        (self.node / "catalog.json").write_bytes(catalog.canonical({"abi":catalog.ABI, "versions":[old], "default":old}))
        before = catalog.selection()
        original_inode = (self.node / "bundles" / old).stat().st_ino
        self.assertEqual(self.make_package("old"), (raw, old))
        delivery.install_tui_kernel(*self.old)
        delivery.install_tui_kernel(*self.new)
        self.assertEqual(catalog.selection(), before)
        self.assertEqual((self.node / "bundles" / old).stat().st_ino, original_inode)
        self.assertEqual(catalog.change("activate", old, self.new[1])["revision"], 1)
        self.assertEqual(catalog.change("rollback", self.new[1], old)["active"], old)

    def test_corrupt_and_untrusted_packages_preserve_installed_version(self):
        """逐项拒绝伪签名、错误目标、数据损坏、多余文件和额外尾部。"""
        active = delivery.install_tui_kernel(*self.old)
        catalog_bytes = (self.node / "catalog.json").read_bytes()
        raw, new = self.new
        with ZipFile(BytesIO(raw)) as z:
            entries = {name:z.read(name) for name in z.namelist()}
        cases = {
            "签名": (self.rewrite({**entries, "manifest.sig": b"x" * 64}), new),
            "目标": (raw, self.old[1]),
            "文件摘要": (self.rewrite({**entries, "tui_direct.py": b"altered"}), new),
            "附加文件": (self.rewrite({**entries, "other": b"extra"}), new),
            "随包公钥": (self.rewrite({**entries, "trust.json": b"{}"}), new),
            "越界路径": (self.rewrite({**entries, "../escaped": b"x"}), new),
            "截断": (raw[:-10], new),
            "尾部损坏": (raw + b"damage", new),
        }
        wrong = self.root / "untrusted-test.pem"
        self.make_key(wrong)
        output = self.root / "wrong.zip"
        self.assertEqual(package_kernel(self.source, wrong, output), new)
        cases["其他签发人"] = (output.read_bytes(), new)
        for label, candidate in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                delivery.install_tui_kernel(*candidate)
            self.assertEqual((self.node / "catalog.json").read_bytes(), catalog_bytes)
            self.assertEqual(catalog.verify(self.old[1])[0], active)
            self.assertEqual(catalog.selection()["active"], self.old[1])
            self.assertFalse((self.node / "bundles" / new).exists())

    def test_missing_and_conflicting_trust(self):
        """首次只接受部署公钥，首次安装后按本地公钥继续核对。"""
        with patch.dict(os.environ, {"V3_NATIVE_RELEASE_PUBLIC_KEY": ""}), self.assertRaises(ValueError):
            delivery.install_tui_kernel(*self.old)
        self.assertFalse((self.node / "catalog.json").exists())
        delivery.install_tui_kernel(*self.old)
        with patch.dict(os.environ, {"V3_NATIVE_RELEASE_PUBLIC_KEY": "b" * 64}), self.assertRaises(ValueError):
            delivery.install_tui_kernel(*self.new)
        self.assertEqual(catalog.available()["versions"], [self.old[1]])
        with patch.dict(os.environ, {"V3_NATIVE_RELEASE_PUBLIC_KEY": ""}):
            delivery.install_tui_kernel(*self.new)
        self.assertEqual(json.loads((self.node / "trust.json").read_bytes())["public_key"], self.public)

    def test_concurrent_idempotent_registration(self):
        """并发登记两版的多次请求只公开两个完整目录。"""
        def install(pair):
            return delivery.install_tui_kernel(*pair)
        with ThreadPoolExecutor(max_workers=8) as pool:
            paths = list(pool.map(install, [self.new, self.old] * 4))
        self.assertEqual(len(set(paths)), 2)
        self.assertCountEqual(catalog.available()["versions"], [self.old[1], self.new[1]])
        for _, version in (self.old, self.new):
            self.assertGreater(len(catalog.verify(version)[1]), 0)
        self.assertEqual(catalog.selection()["revision"], 0)

    def test_interrupted_catalog_publish_and_damaged_existing_candidate(self):
        """目录登记前异常保留活动版，重试校验已落盘的完整候选。"""
        delivery.install_tui_kernel(*self.old)
        raw, new = self.new
        with patch.object(delivery, "atomic_json", side_effect=OSError("模拟目录写入中断")), self.assertRaises(OSError):
            delivery.install_tui_kernel(raw, new)
        self.assertEqual(catalog.available()["versions"], [self.old[1]])
        module = self.node / "bundles" / new / "tui_session.py"
        original = module.read_bytes()
        module.write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            delivery.install_tui_kernel(raw, new)
        self.assertEqual(catalog.available()["versions"], [self.old[1]])
        self.assertEqual(catalog.selection()["active"], self.old[1])
        module.write_bytes(original)
        inode = module.stat().st_ino
        delivery.install_tui_kernel(raw, new)
        self.assertEqual(module.stat().st_ino, inode)
        self.assertEqual(catalog.verify(new)[0], module.parent)

    def test_sender_uid_verifies_after_install_with_private_agent_umask(self):
        """真实 uid 1001 经过只读目录逐文件验摘要，覆盖节点代理的 umask 077。"""
        self.root.chmod(0o755)
        previous = os.umask(0o077)
        try:
            for candidate in (self.old, self.new):
                delivery.install_tui_kernel(*candidate)
        finally:
            os.umask(previous)
        shutil.copyfile(catalog.__file__, self.root / "tui_kernel_catalog.py")
        command = ("import sys; from pathlib import Path; import tui_kernel_catalog as c; "
                   "c.ROOT=Path(sys.argv[1]); assert c.selection()['active']==sys.argv[2]; "
                   "assert all(c.verify(v)[1] for v in sys.argv[2:]); "
                   "assert not any(p.stat().st_mode & 0o222 for p in c.ROOT.glob('bundles/*/**/*.py'))")
        subprocess.run([sys.executable, "-B", "-c", command, self.node, self.old[1], self.new[1]],
                       cwd=self.root, check=True, user=1001, group=1001, extra_groups=[])


if __name__ == "__main__":
    unittest.main()
