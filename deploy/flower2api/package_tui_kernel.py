"""把冻结源码制成独立的 V2 内核 ZIP，输出用于节点安装的清单 SHA256。"""

import argparse
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from build_tui_kernel import build
from source_layout import source_path

sys.path.insert(0, str(source_path(Path(__file__).resolve().parents[2], "orchestrator")))
from tui_kernel_delivery import MAX_PACKAGE_BYTES


def package_kernel(source: Path, output: Path) -> str:
    """生成可重放的独立制品，同一输出路径只接受完全相同的版本。

    :param source: 已冻结的源码检出。
    :param output: 制品目标文件。
    :return: 节点必须核对的清单 SHA256。
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        stage = Path(temporary)
        version = build(source, stage / "bundles")
        folder = stage / "bundles" / version
        package = stage / "release.zip"
        with ZipFile(package, "x", compression=ZIP_STORED) as archive:
            for path in sorted(folder.rglob("*")):
                if path.is_file():
                    entry = ZipInfo(path.relative_to(folder).as_posix())
                    entry.external_attr = 0o100444 << 16
                    archive.writestr(entry, path.read_bytes())
        if package.stat().st_size > MAX_PACKAGE_BYTES:
            raise ValueError("V2 内核包超过节点大小上限")
        # 完成全部校验后才公开产物，并发打包只能复用已经完整落盘的同一包。
        try:
            with package.open("rb") as stream:
                os.fsync(stream.fileno())
            os.link(package, output)
        except FileExistsError:
            if output.is_symlink() or not output.is_file() or output.stat().st_size != package.stat().st_size or output.read_bytes() != package.read_bytes():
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
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(package_kernel(args.source.resolve(strict=True), args.output))
