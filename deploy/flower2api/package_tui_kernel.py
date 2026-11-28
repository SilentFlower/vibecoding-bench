"""把冻结源码制成单件独立签名的 V2 内核 ZIP，输出用于节点安装的清单 SHA256。"""

import argparse
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from build_tui_kernel import build
from system_release import sign_file
from tui_kernel_delivery import MAX_PACKAGE_BYTES, _archive_files


def package_kernel(source: Path, key: Path, output: Path) -> str:
    """生成可重放的独立制品，同一输出路径只接受完全相同的版本。

    :param source: 已冻结的源码检出。
    :param key: 受信签发端持有的独立内核 Ed25519 PEM。
    :param output: 制品目标文件。
    :return: 节点必须核对的清单 SHA256。
    """
    public = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"],
                                     stdin=subprocess.DEVNULL, timeout=10)
    if len(public) != 44 or not public.startswith(bytes.fromhex("302a300506032b6570032100")):
        raise ValueError("内核签发密钥必须为 Ed25519")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        stage = Path(temporary)
        version = build(source, stage / "bundles")
        folder = stage / "bundles" / version
        sign_file(folder / "manifest.json", key)
        package = stage / "release.zip"
        with ZipFile(package, "x", compression=ZIP_STORED) as archive:
            for path in sorted(folder.rglob("*")):
                if path.is_file():
                    entry = ZipInfo(path.relative_to(folder).as_posix())
                    entry.external_attr = 0o100444 << 16
                    archive.writestr(entry, path.read_bytes())
        if package.stat().st_size > MAX_PACKAGE_BYTES:
            raise ValueError("V2 内核包超过节点大小上限")
        raw = package.read_bytes()
        _archive_files(raw, version, public[-32:].hex())
        # 完成全部校验后才公开产物，并发签发只能复用已经完整落盘的同一包。
        try:
            with package.open("rb") as stream:
                os.fsync(stream.fileno())
            os.link(package, output)
        except FileExistsError:
            if output.is_symlink() or not output.is_file() or output.stat().st_size != len(raw) or output.read_bytes() != raw:
                raise ValueError("目标路径已存在其他内核制品") from None
        directory = os.open(output.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--key", required=True, type=Path, help="内核专用签发私钥 PEM")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(package_kernel(args.source.resolve(strict=True), args.key, args.output))
