"""在独立 Git 仓库验证本轮范围校验与已有暂存内容保护。"""

from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from unittest import TestCase

from scoped_git_check import staged_outside, verify_scoped


class ScopedGitTests(TestCase):
    """使用真实索引、提交和范围外工作区文件覆盖收尾行为。"""

    def setUp(self):
        """创建只含合成内容的独立仓库。@return 无。"""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "范围校验夹具")
        self.git("config", "user.email", "scope@example.invalid")
        for name in ("planned.txt", "staged.txt", "unstaged.txt", "new-stage.txt"):
            (self.root / name).write_text("原内容\n")
        self.git("add", "--", "planned.txt", "staged.txt", "unstaged.txt", "new-stage.txt")
        self.git("commit", "-qm", "合成基线")

    def git(self, *arguments):
        """在合成仓库执行测试命令。@param arguments Git 参数。@return 标准输出。"""
        return run(["git", "-C", str(self.root), *arguments], check=True,
                   capture_output=True, text=True).stdout

    def test_unrelated_dirty_files_and_staged_content_survive_scoped_commit(self):
        """范围外的暂存、未暂存和未跟踪文件共存时，指定提交通过并保留内容。@return 无。"""
        (self.root / "staged.txt").write_text("保留的暂存内容  \n")
        self.git("add", "--", "staged.txt")
        (self.root / "unstaged.txt").write_text("保留的工作区内容\n")
        (self.root / "untracked.txt").write_text("保留的新文件\n")
        (self.root / "planned.txt").write_text("本次修改\n")
        before = staged_outside(self.root, ["planned.txt"])
        self.assertTrue(verify_scoped(self.root, ["planned.txt"], staged_before=before)["verified"])
        self.git("add", "--", "planned.txt")
        self.git("commit", "--only", "-qm", "合成范围提交", "--", "planned.txt")
        self.assertTrue(verify_scoped(self.root, ["planned.txt"], commit="HEAD",
                                      staged_before=before)["commit_verified"])
        self.assertEqual(staged_outside(self.root, ["planned.txt"]), before)
        self.assertEqual((self.root / "unstaged.txt").read_text(), "保留的工作区内容\n")
        self.assertEqual((self.root / "untracked.txt").read_text(), "保留的新文件\n")

    def test_new_unrelated_staged_entries_do_not_expand_authorized_scope(self):
        """新加入的范围外暂存条目由原操作者保留，当前检查仍只覆盖授权路径。@return 无。"""
        before = staged_outside(self.root, ["planned.txt"])
        (self.root / "new-stage.txt").write_text("并行修改\n")
        self.git("add", "--", "new-stage.txt")
        self.assertTrue(verify_scoped(self.root, ["planned.txt"], staged_before=before)["verified"])

    def test_actual_commit_outside_scope_is_rejected(self):
        """实际提交包含清单外文件时，仍按原授权范围拒绝。@return 无。"""
        for name in ("planned.txt", "unstaged.txt"):
            (self.root / name).write_text("合成修改\n")
        self.git("add", "--", "planned.txt", "unstaged.txt")
        self.git("commit", "-qm", "合成越界提交")
        with self.assertRaisesRegex(ValueError, "提交范围"):
            verify_scoped(self.root, ["planned.txt"], commit="HEAD")

    def test_original_staged_entry_is_still_protected(self):
        """原有范围外暂存内容被撤销时，保护校验仍能识别。@return 无。"""
        (self.root / "staged.txt").write_text("原有待保留内容\n")
        self.git("add", "--", "staged.txt")
        before = staged_outside(self.root, ["planned.txt"])
        self.git("restore", "--staged", "--", "staged.txt")
        with self.assertRaisesRegex(ValueError, "暂存条目"):
            verify_scoped(self.root, ["planned.txt"], staged_before=before)
