"""从手动发布工作流生成 V2 内核包及来源、摘要记录。"""

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from package_tui_kernel import package_kernel
from release_ci import validate_publish_source
from system_update_contract import REPOSITORY, REV_RE, SHA_RE, safe_read, strict_json
from tui_kernel_catalog import canonical
from tui_kernel_delivery import MAX_PACKAGE_BYTES, _archive_files

REPO = Path(__file__).resolve().parents[2]
TAG = re.compile(r"tui-kernel-[1-9][0-9]*-[1-9][0-9]*")
PACKAGE = "tui-kernel.zip"
SCHEMA = "flower-v2-kernel-release/1"


def verify_release(directory: Path, tag: str) -> dict:
    """核对所选发行记录与制品内容。

    :param directory: 已下载的一批发行附件所在目录。
    :param tag: 管理员所选发行标签。
    :return: 已核对的来源提交、ZIP 和清单摘要。
    """
    if not TAG.fullmatch(tag):
        raise ValueError("内核发行标签格式无效")
    release = strict_json(safe_read(directory / "release.json"))
    if (set(release) != {"schema", "repository", "tag", "source", "workflow_source", "manifest_sha256", "package_sha256", "package_bytes"}
            or release["schema"] != SCHEMA or release["repository"] != REPOSITORY or release["tag"] != tag
            or any(not isinstance(release[key], str) or not REV_RE.fullmatch(release[key]) for key in ("source", "workflow_source"))
            or not isinstance(release["manifest_sha256"], str) or not SHA_RE.fullmatch(release["manifest_sha256"])
            or type(release["package_bytes"]) is not int or not 0 < release["package_bytes"] <= MAX_PACKAGE_BYTES):
        raise ValueError("内核发行来源或合同不符")
    raw = safe_read(directory / PACKAGE, release["package_bytes"])
    if len(raw) != release["package_bytes"] or sha256(raw).hexdigest() != release["package_sha256"]:
        raise ValueError("内核发行 ZIP 长度或摘要不符")
    _archive_files(raw, release["manifest_sha256"])
    return release


def prepare_release(repo: Path, source_repo: Path, directory: Path) -> dict:
    """为当前受信 CI 批次生成独立内核包及可验证的来源记录。

    :param repo: 手动发布的受信工作流检出。
    :param source_repo: 同仓已审定的完整源码提交检出，只作为制品输入。
    :param directory: 本次独占的全新输出目录。
    :return: 源码提交、制品及清单摘要。
    """
    batch = validate_publish_source()
    if os.environ.get("GITHUB_REF") != "refs/heads/flower2api":
        raise ValueError("内核发布必须使用受信 flower2api 分支的手动发布入口")
    tag = batch.replace("ci-", "tui-kernel-", 1)
    workflow_source = os.environ["GITHUB_SHA"]
    source = os.environ.get("TUI_KERNEL_SOURCE_SHA", "")
    if not REV_RE.fullmatch(source):
        raise ValueError("内核发布必须明确提供已审定的完整源码 SHA")
    for checkout, expected in ((repo, workflow_source), (source_repo, source)):
        if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip() != expected:
            raise ValueError("内核发布或源码检出与手动确认的提交不符")
    if directory.exists():
        raise FileExistsError("内核发行输出目录已存在")
    with TemporaryDirectory(dir=directory.parent) as temporary:
        work = Path(temporary)
        # 只从已提交的对象构建，忽略 runner 的缓存、生成文件及未登记的插件内容。
        snapshot = subprocess.check_output(["git", "archive", source, "--", "images/account"], cwd=source_repo)
        with tarfile.open(fileobj=BytesIO(snapshot)) as archive:
            archive.extractall(work / "source", filter="data")
        stage = work / "assets"
        stage.mkdir()
        manifest = package_kernel(work / "source", stage / PACKAGE)
        raw = (stage / PACKAGE).read_bytes()
        metadata = {"schema": SCHEMA, "repository": REPOSITORY, "tag": tag, "source": source, "workflow_source": workflow_source,
                    "manifest_sha256": manifest, "package_sha256": sha256(raw).hexdigest(), "package_bytes": len(raw)}
        (stage / "release.json").write_bytes(canonical(metadata))
        stage.rename(directory)
        return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="为当前受信手动工作流生成精确发行附件")
    prepare.add_argument("--output", required=True, type=Path)
    prepare.add_argument("--source-checkout", required=True, type=Path)
    check = commands.add_parser("verify", help="核对发行记录与内核包")
    check.add_argument("--directory", required=True, type=Path)
    check.add_argument("--tag", required=True)
    args = parser.parse_args()
    value = (prepare_release(REPO, args.source_checkout, args.output) if args.command == "prepare"
             else verify_release(args.directory, args.tag))
    print(json.dumps(value, ensure_ascii=False))
