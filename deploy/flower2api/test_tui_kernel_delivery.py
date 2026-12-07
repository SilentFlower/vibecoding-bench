"""在临时目录核对节点入库、已有选择、并发重试和只读账号进程。"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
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
from uuid import uuid4
from zipfile import ZipFile

from build_tui_kernel import build
from package_tui_kernel import package_kernel
import tui_kernel_catalog as catalog
import tui_kernel_delivery as delivery
from tui_kernel_update import update_kernel


@unittest.skipUnless(os.getuid() == 0, "运行目录强制归属 root，账号读回使用独立 uid 1001")
class KernelDeliveryTest(unittest.TestCase):
    """节点持久目录的打包和入库合同。"""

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
        for name in ("tui_source.py", "tui_session.py", "tui_direct.py", "passthrough.py",
                     "tui-mod/.claude-plugin/plugin.json"):
            path = self.modules / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        self.enterContext(patch.object(catalog, "ROOT", self.node))
        self.old = self.make_package("old")
        self.new = self.make_package("new")

    def make_package(self, value):
        """冻结并打包一个测试版本。@param value 版本内容。@return 包和摘要。"""
        (self.modules / "tui_session.py").write_text(value)
        path = self.root / (value + ".zip")
        expected = package_kernel(self.source, path)
        return path.read_bytes(), expected

    @staticmethod
    def rewrite(entries):
        """编码对照包。@param entries 条目及内容。@return ZIP。"""
        result = BytesIO()
        with ZipFile(result, "w") as archive:
            for name, raw in entries.items():
                archive.writestr(name, raw)
        return result.getvalue()

    def system_request(self, original, target, package=None):
        """冻结一次合成系统更新。@param original 原镜像。@param target 目标镜像。@param package 配套制品。@return 原操作数据。"""
        kernel = None
        if package:
            raw, digest = package
            kernel = {'abi': catalog.ABI, 'manifest_sha256': digest, 'sha256': sha256(raw).hexdigest(), 'size': len(raw)}
        return {'operation': uuid4().hex, 'original_image': 'sha256:' + original * 64,
            'target_image': 'sha256:' + target * 64, 'kernel': kernel}

    def test_system_update_stages_retries_and_restores_only_the_exact_selection(self):
        """登记和激活各有边界，并发手动选择及另一节点保留。@return 无。"""
        delivery.install_tui_kernel(*self.old)
        request = self.system_request('a', 'b', self.new)
        path = self.root / 'new.zip'
        before = catalog.selection()
        other_node = self.root / 'other-node'
        other_node.mkdir(mode=0o755)
        delivery.install_tui_kernel(*self.old, root=other_node)
        with self.assertRaisesRegex(ValueError, '包与镜像声明不符'):
            update_kernel(self.node, 'stage', request, self.root / 'old.zip')
        self.assertEqual(catalog.selection(), before)
        self.assertEqual(update_kernel(self.node, 'stage', request, path)['selection'], before)
        self.assertIn(self.new[1], catalog.available()['versions'])
        selected = update_kernel(self.node, 'apply', request, path)['selection']
        self.assertEqual(selected, {'active': self.new[1], 'previous': self.old[1], 'revision': 1})
        self.assertEqual(update_kernel(self.node, 'apply', request, path)['selection'], selected)
        with self.assertRaisesRegex(ValueError, '来源已变化'):
            update_kernel(self.node, 'restore', {**request, 'target_image': 'sha256:' + 'c' * 64})
        restored = update_kernel(self.node, 'restore', request)['selection']
        self.assertEqual(restored['active'], self.old[1])
        self.assertEqual(update_kernel(self.node, 'restore', request)['selection'], restored)
        self.assertEqual(catalog.selection(other_node), before)
        retry = self.system_request('a', 'b', self.new)
        update_kernel(self.node, 'stage', retry, path)
        unrelated = self.make_package('operator')
        delivery.install_tui_kernel(*unrelated)
        catalog.change('activate', self.old[1], unrelated[1])
        with self.assertRaisesRegex(ValueError, '其他变更'):
            update_kernel(self.node, 'apply', retry, path)
        self.assertEqual(catalog.selection()['active'], unrelated[1])

    def test_first_install_and_legacy_downgrade_keep_reusable_bundles(self):
        """首次登记、跨多版回退到无目录旧版和中断恢复复用原制品。@return 无。"""
        first = self.system_request('a', 'b', self.old)
        second = self.system_request('b', 'c', self.new)
        update_kernel(self.node, 'apply', first, self.root / 'old.zip')
        active = update_kernel(self.node, 'apply', second, self.root / 'new.zip')['selection']
        rollback = self.system_request('c', 'a')
        self.assertIsNone(update_kernel(self.node, 'apply', rollback)['selection'])
        self.assertTrue(all((self.node / 'bundles' / package[1]).is_dir() for package in (self.old, self.new)))
        with self.assertRaises(FileNotFoundError):
            catalog.selection()
        self.assertEqual(update_kernel(self.node, 'restore', rollback)['selection'], active)
        again = self.system_request('c', 'a')
        self.assertIsNone(update_kernel(self.node, 'apply', again)['selection'])
        update_kernel(self.node, 'apply', self.system_request('a', 'b', self.old), self.root / 'old.zip')
        self.assertEqual(set(catalog.available()['versions']), {self.old[1], self.new[1]})

    def test_restore_before_apply_fences_timed_out_worker(self):
        """超时回退先落盘时拒绝迟到的节点写入。@return 无。"""
        request = self.system_request('a', 'b', self.new)
        self.assertIsNone(update_kernel(self.node, 'restore', request)['selection'])
        with self.assertRaisesRegex(ValueError, '其他变更'):
            update_kernel(self.node, 'apply', request, self.root / 'new.zip')
        self.assertFalse((self.node / 'catalog.json').exists())

    def test_reproducible_packages_and_legacy_catalog(self):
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

    def test_corrupt_packages_preserve_installed_version(self):
        """逐项拒绝错误目标、数据损坏、多余文件和额外尾部。"""
        active = delivery.install_tui_kernel(*self.old)
        catalog_bytes = (self.node / "catalog.json").read_bytes()
        raw, new = self.new
        with ZipFile(BytesIO(raw)) as z:
            entries = {name:z.read(name) for name in z.namelist()}
        cases = {
            "目标": (raw, self.old[1]),
            "文件摘要": (self.rewrite({**entries, "tui_direct.py": b"altered"}), new),
            "附加文件": (self.rewrite({**entries, "other": b"extra"}), new),
            "随包公钥": (self.rewrite({**entries, "trust.json": b"{}"}), new),
            "越界路径": (self.rewrite({**entries, "../escaped": b"x"}), new),
            "截断": (raw[:-10], new),
            "尾部损坏": (raw + b"damage", new),
        }
        for label, candidate in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                delivery.install_tui_kernel(*candidate)
            self.assertEqual((self.node / "catalog.json").read_bytes(), catalog_bytes)
            self.assertEqual(catalog.verify(self.old[1])[0], active)
            self.assertEqual(catalog.selection()["active"], self.old[1])
            self.assertFalse((self.node / "bundles" / new).exists())

    def test_legacy_package_and_catalog_without_keys(self):
        """旧清单保持原摘要，已安装的版本可以继续回退。"""
        raw, old = self.old
        with ZipFile(BytesIO(raw)) as archive:
            self.assertNotIn("manifest.sig", archive.namelist())
            entries = {name: archive.read(name) for name in archive.namelist()}
        legacy = self.rewrite({**entries, "manifest.sig": bytes(64)})
        target = delivery.install_tui_kernel(legacy, old)
        self.assertFalse((target / "manifest.sig").exists())
        self.assertFalse((self.node / "trust.json").exists())
        delivery.install_tui_kernel(*self.new)
        catalog.change("activate", old, self.new[1])
        self.assertEqual(catalog.change("rollback", self.new[1], old)["active"], old)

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
