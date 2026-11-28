"""从受信的手动工作流生成 V2 内核发行附件，支持按已登记公钥离线复核。"""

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
from system_release import REPO, sign_file
from system_update_contract import REPOSITORY, REV_RE, SHA_RE, safe_read, verify_signed
from tui_kernel_catalog import canonical
from tui_kernel_delivery import MAX_PACKAGE_BYTES, _archive_files

TAG = re.compile(r"tui-kernel-[1-9][0-9]*-[1-9][0-9]*")
PACKAGE = "tui-kernel.zip"
SCHEMA = "flower-v2-kernel-release/1"


def verify_release(directory: Path, public: str, tag: str) -> dict:
    """用节点管理方固化的公钥验证发行来源和完整制品。

    :param directory: 已下载的一批发行附件所在目录。
    :param public: 从部署策略取得的原始 Ed25519 公钥小写 hex。
    :param tag: 管理员所选发行标签。
    :return: 经过独立验签的来源提交、ZIP 和清单摘要。
    """
    if not TAG.fullmatch(tag):
        raise ValueError("内核发行标签格式无效")
    release = verify_signed(safe_read(directory / "release.json"), safe_read(directory / "release.sig", 64), public)
    if (set(release) != {"schema", "repository", "tag", "source", "workflow_source", "manifest_sha256", "package_sha256", "package_bytes"}
            or release["schema"] != SCHEMA or release["repository"] != REPOSITORY or release["tag"] != tag
            or any(not isinstance(release[key], str) or not REV_RE.fullmatch(release[key]) for key in ("source", "workflow_source"))
            or not isinstance(release["manifest_sha256"], str) or not SHA_RE.fullmatch(release["manifest_sha256"])
            or type(release["package_bytes"]) is not int or not 0 < release["package_bytes"] <= MAX_PACKAGE_BYTES):
        raise ValueError("内核发行来源或合同不符")
    raw = safe_read(directory / PACKAGE, release["package_bytes"])
    if len(raw) != release["package_bytes"] or sha256(raw).hexdigest() != release["package_sha256"]:
        raise ValueError("内核发行 ZIP 长度或摘要不符")
    _archive_files(raw, release["manifest_sha256"], public)
    return release


def prepare_release(repo: Path, source_repo: Path, directory: Path) -> dict:
    """为当前受信 CI 批次生成独立签名包及可验证的来源记录。

    :param repo: 手动发布的受信工作流检出。
    :param source_repo: 同仓已审定的完整源码提交检出，只作为制品输入。
    :param directory: 本次独占的全新输出目录。
    :return: 经固定公钥回验的发行事实。
    """
    batch = validate_publish_source()
    if os.environ.get("GITHUB_REF") != "refs/heads/flower2api":
        raise ValueError("内核签发必须使用受信 flower2api 分支的手动发布入口")
    tag = batch.replace("ci-", "tui-kernel-", 1)
    workflow_source = os.environ["GITHUB_SHA"]
    source = os.environ.get("TUI_KERNEL_SOURCE_SHA", "")
    if not REV_RE.fullmatch(source):
        raise ValueError("内核签发必须明确提供已审定的完整源码 SHA")
    public = os.environ.get("V3_NATIVE_RELEASE_PUBLIC_KEY", "")
    secret = os.environ.get("V3_NATIVE_RELEASE_PRIVATE_KEY", "")
    if not SHA_RE.fullmatch(public) or not secret.strip():
        raise ValueError("内核发布必须配置专用私钥及对应节点的固定公钥")
    for checkout, expected in ((repo, workflow_source), (source_repo, source)):
        if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip() != expected:
            raise ValueError("内核签发或源码检出与手动确认的提交不符")
    if directory.exists():
        raise FileExistsError("内核发行输出目录已存在")
    with TemporaryDirectory(dir=directory.parent) as temporary:
        work = Path(temporary)
        key = work / "signing.pem"
        with key.open("x") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(secret)
        # 只从已提交的对象构建，忽略 runner 的缓存、生成文件及未登记的插件内容。
        snapshot = subprocess.check_output(["git", "archive", source, "--", "images/account"], cwd=source_repo)
        with tarfile.open(fileobj=BytesIO(snapshot)) as archive:
            archive.extractall(work / "source", filter="data")
        stage = work / "assets"
        stage.mkdir()
        manifest = package_kernel(work / "source", key, stage / PACKAGE)
        raw = (stage / PACKAGE).read_bytes()
        metadata = {"schema": SCHEMA, "repository": REPOSITORY, "tag": tag, "source": source, "workflow_source": workflow_source,
                    "manifest_sha256": manifest, "package_sha256": sha256(raw).hexdigest(), "package_bytes": len(raw)}
        (stage / "release.json").write_bytes(canonical(metadata))
        sign_file(stage / "release.json", key)
        verified = verify_release(stage, public, tag)
        # 三件附件均通过节点公钥验签后才交给下一个发布步骤。
        stage.rename(directory)
        return verified


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="为当前受信手动工作流生成精确发行附件")
    prepare.add_argument("--output", required=True, type=Path)
    prepare.add_argument("--source-checkout", required=True, type=Path)
    check = commands.add_parser("verify", help="从已绑定的部署公钥核对三件发行附件")
    check.add_argument("--directory", required=True, type=Path)
    check.add_argument("--public-key", required=True)
    check.add_argument("--tag", required=True)
    args = parser.parse_args()
    value = (prepare_release(REPO, args.source_checkout, args.output) if args.command == "prepare"
             else verify_release(args.directory, args.public_key, args.tag))
    print(json.dumps(value, ensure_ascii=False))
