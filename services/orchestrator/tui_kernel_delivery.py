"""按管理员指定的清单摘要安装并登记 V2 会话内核。"""

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from stat import S_IFMT, S_IFREG
from struct import Struct
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from runtime_files import atomic_json, directory_fd
from system_update_contract import MANIFEST_LIMIT, strict_json
import tui_kernel_catalog as catalog

MAX_PACKAGE_BYTES = 16 * 1024 * 1024
_MAX_MEMBERS = 512
_ZIP_END = Struct("<4s4H2IH")
_MANIFEST = "manifest.json"
_LEGACY_SIGNATURE = "manifest.sig"  # 旧包的附带元数据，不装入运行目录。


def _archive_files(package, expected):
    # 此格式只有一个卷，大小上限远低于 ZIP64。先限中央目录，避免伪造条目耗尽解析内存。
    if len(package) < _ZIP_END.size:
        raise ValueError("V2 内核包缺少完整目录")
    magic, disk, first, count, total, size, start, comment = _ZIP_END.unpack_from(package, len(package) - _ZIP_END.size)
    if (magic != b"PK\x05\x06" or disk or first or comment or count != total or not 0 < count <= _MAX_MEMBERS
            or size > 1024 * 1024 or start + size != len(package) - _ZIP_END.size):
        raise ValueError("V2 内核包结束记录无效")
    try:
        with ZipFile(BytesIO(package)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if (len(entries) != count or len(names) != len(entries)
                    or _MANIFEST not in names
                    or sum(item.file_size for item in entries) > MAX_PACKAGE_BYTES):
                raise ValueError("V2 内核包条目数量、大小或清单无效")
            for entry in entries:
                parts = entry.filename.split("/")
                if (entry.filename != entry.orig_filename or any(p in ("", ".", "..") for p in parts)
                        or "\\" in entry.filename or not entry.filename.isprintable()
                        or any(len(part.encode()) > 255 for part in parts) or len(parts) > 16
                        or entry.compress_type != ZIP_STORED or entry.compress_size != entry.file_size
                        or entry.flag_bits & ~0x800 or S_IFMT(entry.external_attr >> 16) not in (0, S_IFREG)
                        or entry.external_attr & 0x10):
                    raise ValueError("V2 内核包包含不支持的路径或文件类型")
            if archive.getinfo(_MANIFEST).file_size > MANIFEST_LIMIT:
                raise ValueError("V2 内核清单过大")
            raw = archive.read(_MANIFEST)
            manifest = strict_json(raw)
            if (set(manifest) != {"abi", "files"} or manifest["abi"] != catalog.ABI
                    or raw != catalog.canonical(manifest) or sha256(raw).hexdigest() != expected):
                raise ValueError("V2 内核清单与目标摘要不符")
            files = manifest["files"]
            if (not isinstance(files, dict) or names - {_MANIFEST, _LEGACY_SIGNATURE} != set(files)
                    or not {"tui_source.py", "tui_session.py", "tui_direct.py"} <= files.keys()):
                raise ValueError("V2 内核包与文件清单不符")
            contents = {_MANIFEST: raw}
            for name, digest in files.items():
                if any(parent.as_posix() in names for parent in Path(name).parents):
                    raise ValueError("V2 内核包存在目录和文件同名")
                data = archive.read(name)
                if sha256(data).hexdigest() != digest:
                    raise ValueError("V2 内核包文件摘要无效")
                contents[name] = data
            return contents
    except (BadZipFile, EOFError, UnicodeError, NotImplementedError) as error:
        raise ValueError("V2 内核包结构损坏") from error


def _sync_directory(path):
    directory = directory_fd(path)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _publish_bundle(parent, expected, contents):
    destination = parent / expected
    if not destination.exists():
        with TemporaryDirectory(dir=parent) as temporary:
            stage = Path(temporary) / "bundle"
            stage.mkdir(mode=0o755)
            for name, data in contents.items():
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as output:
                    output.write(data)
                    output.flush()
                    os.fchmod(output.fileno(), 0o444)
                    os.fsync(output.fileno())
            # 账号会复制插件目录，目录权限由节点在发布时统一设置。
            directories = [path for path in stage.rglob("*") if path.is_dir()]
            for path in [*reversed(directories), stage]:
                path.chmod(0o755)
                _sync_directory(path)
            stage.rename(destination)
    else:
        # 崩溃可留下已落盘、未登记的目录。重试必须复核本地内容再补目录登记。
        catalog.verify_bundle(destination, expected)
    _sync_directory(parent)
    return destination


def install_tui_kernel(package: bytes, expected: str, *, root: Path | None = None) -> Path:
    """按预期摘要验证内核包并原子登记；首件作为初始默认，后续由现有切换接口选择。

    :param package: 完整、有界的无压缩 ZIP 字节。
    :param expected: 调用方要求安装的清单 SHA256。
    :param root: 节点受信内核库，默认取本节点部署路径。
    :return: 已核对的不可变内核目录。
    """
    if (not isinstance(package, bytes) or not 0 < len(package) <= MAX_PACKAGE_BYTES
            or not isinstance(expected, str) or not catalog.IDENTIFIER.fullmatch(expected)):
        raise ValueError("V2 内核包大小或目标摘要无效")
    root = catalog.ROOT if root is None else root
    catalog._trusted(root, True)
    contents = _archive_files(package, expected)
    # 完整性检查在锁外完成，只序列化目录发布和版本登记。
    with catalog._locked(root) as directory:
        return _install_verified(root, directory, expected, contents)


def _install_verified(root, directory, expected, contents, retained=()):
    try:
        versions = catalog.available(root)
    except FileNotFoundError:
        if (root / "selection.json").exists():
            raise ValueError("V2 内核版本目录丢失，已有选择需要恢复") from None
        versions = {"abi": catalog.ABI, "default": expected, "versions": [v for v in retained if v != expected]}
    bundles = root / "bundles"
    bundles.mkdir(mode=0o755, exist_ok=True)
    catalog._trusted(bundles, True)
    # 节点代理运行于 umask 077，账号 worker 需要从只读挂载穿过 bundles。
    bundles.chmod(0o755)
    destination = _publish_bundle(bundles, expected, contents)
    if expected not in versions["versions"]:
        atomic_json(root / "catalog.json", {**versions, "versions": [*versions["versions"], expected]}, mode=0o644)
    os.fsync(directory)
    return destination
