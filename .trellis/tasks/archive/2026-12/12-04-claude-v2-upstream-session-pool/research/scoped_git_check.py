"""只核对本次授权路径和提交结果；Git 写入授权继续由原 Push 流程所有。"""

from argparse import ArgumentParser
import json
from pathlib import Path
from subprocess import run


def _git(repo: Path, *arguments: str) -> str:
    return run(["git", "--literal-pathspecs", "-C", str(repo), *arguments],
               check=True, capture_output=True, text=True).stdout


def staged_outside(repo: Path, files: list[str]) -> dict[str, list[str]]:
    """保存范围外已暂存条目的索引身份。
    @param repo Git 仓库。@param files 本次授权精确路径。@return 路径与已有索引条目。
    """
    scope = set(files)
    staged = set(filter(None, _git(repo, "diff", "--cached", "--name-only", "-z").split("\0"))) - scope
    result: dict[str, list[str]] = {path: [] for path in staged}
    if not staged:
        return result
    for entry in _git(repo, "ls-files", "--stage", "-z", "--", *sorted(staged)).split("\0"):
        if entry:
            identity, path = entry.split("\t", 1)
            result[path].append(identity)
    return result


def verify_scoped(repo: Path, files: list[str], *, commit: str | None = None,
                  staged_before: dict[str, list[str]] | None = None) -> dict:
    """核对指定路径、实际提交集及原有范围外暂存条目。
    @param repo Git 仓库。@param files 已确认的精确文件集合。@param commit 可选实际提交。
    @param staged_before 可选，操作前的范围外索引身份。@return 本次范围验证结果。
    """
    # 空清单不能退化为对全仓执行 diff；其它文件的工作状态由各自操作者所有。
    if not files:
        raise ValueError("本次提交范围为空")
    _git(repo, "diff", "--check", "--", *files)
    _git(repo, "diff", "--cached", "--check", "--", *files)
    if commit is not None:
        actual = set(filter(None, _git(repo, "diff-tree", "--root", "--no-commit-id",
                                       "--name-only", "-r", "-z", commit).split("\0")))
        if actual != set(files):
            raise ValueError("实际提交范围与本次授权清单不符")
    current = staged_outside(repo, files)
    for path, identity in (staged_before or {}).items():
        if current.get(path) != identity:
            raise ValueError(f"原有范围外暂存条目发生变化：{path}")
    return {"verified": True, "scope_files": len(set(files)),
            "commit_verified": commit is not None, "preserved_staged": len(staged_before or {})}


def main() -> None:
    """输出指定范围的校验结果或索引快照。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--files", type=Path, required=True, help="精确文件路径的 JSON 数组")
    parser.add_argument("--commit")
    parser.add_argument("--snapshot-staged", action="store_true")
    parser.add_argument("--staged-before", type=Path)
    args = parser.parse_args()
    files = json.loads(args.files.read_text())
    if args.snapshot_staged:
        result = staged_outside(args.repo, files)
    else:
        before = json.loads(args.staged_before.read_text()) if args.staged_before else None
        result = verify_scoped(args.repo, files, commit=args.commit, staged_before=before)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
