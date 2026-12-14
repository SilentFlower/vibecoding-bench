"""离线核对 Flower 平台发布材料。仅使用公开验签信息和已下载的发行附件。"""

from __future__ import annotations

import argparse
from hashlib import sha256
import os
from pathlib import Path
import sys

from platform_version import read_version, signed_changes
from system_update_contract import (
    INDEX_LIMIT, ROLES, safe_read, strict_json, validate_index, validate_migration_evidence,
    validate_migration_plan, validate_release, verify_signed,
)


def _asset(directory: Path, entry: dict) -> bytes:
    """按签名元数据核对附件。@param directory 临时材料目录。@param entry 附件记录。@return 原始字节。"""
    raw = safe_read(directory / entry["name"])
    if len(raw) != entry["size"] or sha256(raw).hexdigest() != entry["sha256"]:
        raise ValueError(f"附件与签名摘要不符，文件为 {entry['name']}")
    return raw


def verify_release(directory: Path, public_key: str, tag: str, revision: str) -> dict:
    """核对授权批次、受信目录和发布附件。
    @param directory 本批次的本地材料目录。@param public_key 部署信任的 Ed25519 公钥。
    @param tag 由工作流运行号和尝试号确定的标签。@param revision 已确认的完整源码提交。
    @return 已验证的发行清单。
    """
    index = validate_index(verify_signed(
        safe_read(directory / "index.json", INDEX_LIMIT), safe_read(directory / "index.sig", 64),
        public_key, INDEX_LIMIT,
    ))
    # 验证期间可能已有更新批次发布。按本次运行定位，避免把最新一条当成本次成果。
    entry = next((item for item in index["releases"] if item["release"] == tag), None)
    if entry is None:
        raise ValueError("受信目录中尚无目标批次，请核对实际发布进度")
    release = validate_release(verify_signed(
        _asset(directory, entry["manifest"]), safe_read(directory / "system-release.sig", 64), public_key,
    ))
    if release["release"] != tag or release["sequence"] != entry["sequence"]:
        raise ValueError("发行清单与目录的批次或序号不符")
    if release["changes"] != signed_changes(read_version(directory / "platform-release.json")):
        raise ValueError("签名版本或更新说明与确认的源码不符")
    for role in ROLES:
        component = release[role]
        if component["revision"] != revision or "system-" + component["release"] != tag:
            raise ValueError(f"{role} 镜像的源码或批次不符")
        _asset(directory, release["build_manifests"][role])
    if release["schema_version"] == 2:
        migrations = release["migrations"]
        validate_migration_plan(strict_json(_asset(directory, migrations["plan"])), release)
        validate_migration_evidence(strict_json(_asset(directory, migrations["evidence"])), release)
    return release


def main(argv: list[str] | None = None) -> int:
    """检查本地签名材料，输出供主控核对的大包信息。@param argv 命令行参数。@return 退出码。"""
    parser = argparse.ArgumentParser(description="核验本地 Flower 发行材料，使用 V3_SYSTEM_RELEASE_PUBLIC_KEY 公钥")
    parser.add_argument("--directory", type=Path, required=True, help="同批次签名目录、发行附件及版本说明所在目录")
    parser.add_argument("--tag", required=True, help="本次发行的 system-ci-运行号-尝试号")
    parser.add_argument("--revision", required=True, help="已确认的完整源码提交")
    args = parser.parse_args(argv)
    key = os.environ.get("V3_SYSTEM_RELEASE_PUBLIC_KEY", "").strip()
    if not key:
        parser.error("需要已受信的 V3_SYSTEM_RELEASE_PUBLIC_KEY 公钥")
    try:
        release = verify_release(args.directory.absolute(), key, args.tag, args.revision)
    except (OSError, ValueError) as error:
        print(f"发行核验失败。{error}", file=sys.stderr)
        return 1
    bundle = release["bundle"]
    print(f"签名材料通过 {args.tag} {args.revision} {release['changes'].splitlines()[0]}")
    print(f"请核对发行大包 {bundle['name']}，{bundle['size']} 字节，SHA256 {bundle['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
