"""以本节点固定的发行公钥验收并登记独立 V2 会话内核。"""

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from stat import S_IFMT, S_IFREG
from struct import Struct
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from runtime_files import atomic_json, atomic_text, directory_fd
from system_update_contract import MANIFEST_LIMIT, safe_read, strict_json, verify_signed
import tui_kernel_catalog as catalog

MAX_PACKAGE_BYTES = 16 * 1024 * 1024
_MAX_MEMBERS = 512
_ZIP_END = Struct("<4s4H2IH")
_MANIFEST = "manifest.json"
_SIGNATURE = "manifest.sig"


def _trust(root):
    configured = os.environ.get("V3_NATIVE_RELEASE_PUBLIC_KEY", "")
    try:
        policy = root / "trust.json"
        catalog._trusted(policy)
        value = strict_json(safe_read(policy))
    except FileNotFoundError:
        value = {"abi": catalog.ABI, "public_key": configured}
    key = value.get("public_key")
    if (set(value) != {"abi", "public_key"} or value["abi"] != catalog.ABI
            or not isinstance(key, str) or not catalog.IDENTIFIER.fullmatch(key)
            or (configured and configured != key)):
        raise ValueError("V2 内核发行信任策略缺失或不一致")
    return key


def _archive_files(package, expected, public_key):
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
                    or not {_MANIFEST, _SIGNATURE} <= names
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
            if archive.getinfo(_MANIFEST).file_size > MANIFEST_LIMIT or archive.getinfo(_SIGNATURE).file_size != 64:
                raise ValueError("V2 内核签名清单长度无效")
            raw = archive.read(_MANIFEST)
            signature = archive.read(_SIGNATURE)
            try:
                manifest = verify_signed(raw, signature, public_key)
            except ValueError as error:
                raise ValueError("V2 内核发行签名或清单无效") from error
            if (set(manifest) != {"abi", "files"} or manifest["abi"] != catalog.ABI
                    or raw != catalog.canonical(manifest) or sha256(raw).hexdigest() != expected):
                raise ValueError("V2 内核签名清单与目标摘要不符")
            files = manifest["files"]
            if (not isinstance(files, dict) or names - {_MANIFEST, _SIGNATURE} != set(files)
                    or not {"tui_source.py", "tui_session.py", "tui_direct.py"} <= files.keys()):
                raise ValueError("V2 内核包与签名文件清单不符")
            contents = {_MANIFEST: raw}
            for name, digest in files.items():
                if any(parent.as_posix() in names for parent in Path(name).parents):
                    raise ValueError("V2 内核包存在目录和文件同名")
                data = archive.read(name)
                if sha256(data).hexdigest() != digest:
                    raise ValueError("V2 内核包文件摘要无效")
                contents[name] = data
            return contents, signature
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
            # 签名只授权文件内容。权限来自节点合同，目录属主须可写账号插件的会话副本。
            directories = [path for path in stage.rglob("*") if path.is_dir()]
            for path in [*reversed(directories), stage]:
                path.chmod(0o755)
                _sync_directory(path)
            catalog.verify_bundle(stage, expected)
            stage.rename(destination)
    else:
        # 崩溃可留下已落盘、未登记的目录。重试必须复核本地内容再补目录登记。
        catalog.verify_bundle(destination, expected)
    _sync_directory(parent)
    return destination


def install_tui_kernel(package: bytes, expected: str, *, root: Path | None = None) -> Path:
    """验证单个独立签发包并原子登记；首件作为初始默认，后续由现有切换接口选择。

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
    key = _trust(root)
    contents, signature = _archive_files(package, expected, key)
    # 与现有 activate/rollback 共用目录锁。验签和网络传输均位于选择锁之外。
    with catalog._locked(root) as directory:
        if key != _trust(root):
            raise ValueError("验签期间节点的内核发行公钥已变化")
        try:
            versions = catalog.available(root)
        except FileNotFoundError:
            if (root / "selection.json").exists():
                raise ValueError("V2 内核版本目录丢失，已有选择需要恢复") from None
            versions = {"abi": catalog.ABI, "default": expected, "versions": []}
        if not (root / "trust.json").exists():
            atomic_json(root / "trust.json", {"abi": catalog.ABI, "public_key": key}, mode=0o644)
        bundles = root / "bundles"
        bundles.mkdir(mode=0o755, exist_ok=True)
        catalog._trusted(bundles, True)
        # 节点代理运行于 umask 077，账号 worker 需要从只读挂载穿过 bundles。
        bundles.chmod(0o755)
        destination = _publish_bundle(bundles, expected, contents)
        # 旧账号 worker 会拒绝运行目录内的额外文件，分离保存原字节签名供离线复核。
        proofs = root / "signatures"
        proofs.mkdir(mode=0o755, exist_ok=True)
        catalog._trusted(proofs, True)
        proof = proofs / (expected + ".sig.hex")
        if not proof.exists():
            atomic_text(proof, signature.hex(), mode=0o444, replace=False)
        else:
            catalog._trusted(proof)
            if safe_read(proof, 128) != signature.hex().encode():
                raise ValueError("已登记的 V2 内核发行签名不一致")
        if expected not in versions["versions"]:
            atomic_json(root / "catalog.json", {**versions, "versions": [*versions["versions"], expected]}, mode=0o644)
        os.fsync(directory)
        return destination
