"""受管 V2 会话内核的内容寻址制品与在线版本选择。"""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_ISDIR, S_ISREG
from tempfile import NamedTemporaryFile

SENDER_MOUNT = "/run/flower/v2-kernels"
RELEASE_KERNEL = Path("/opt/flower/tui-release-kernel")
DIRECTORY = "v2-kernels"
# 控制容器沿现有数据根写入；账号进程只见本角色的只读绑定。
ROOT = (Path(os.environ.get("BENCH_DATA", "/data")) / DIRECTORY
        if os.environ.get("V3_ROLE") in ("orchestrator", "node-control") else Path(SENDER_MOUNT))
IDENTIFIER = re.compile(r"[a-f0-9]{64}")
ABI = "flower-v2-source/1"


def _trusted(path, directory=False):
    info = path.lstat()
    if (info.st_uid != 0 or info.st_mode & 0o022
            or not (S_ISDIR(info.st_mode) if directory else S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise ValueError("内核制品需要受信发布目录")


def _read(path):
    _trusted(path)
    return json.loads(path.read_bytes())


def canonical(value):
    """序列化可独立校验的制品清单。@param value 清单。@return 稳定字节。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def available(root=None):
    """读取节点版本目录。@param root 节点制品库。@return 已批准的初始版本与可选版本。"""
    root = ROOT if root is None else root
    _trusted(root, True)
    data = _read(root / "catalog.json")
    versions = data["versions"]
    if (data.get("abi") != ABI or not isinstance(versions, list) or not versions
            or any(not isinstance(v, str) or not IDENTIFIER.fullmatch(v) for v in versions)
            or data.get("default") not in versions):
        raise ValueError("V2 内核目录格式错误")
    return data


def verify(version, *, allow_image=False, root=None):
    """核验整份运行件。@param version 制品摘要。@param allow_image 能否使用镜像配套内核。@param root 节点制品库。@return 根目录及文件摘要表。"""
    root = ROOT if root is None else root
    if version not in available(root)["versions"]:
        if allow_image:
            return verify_bundle(RELEASE_KERNEL, version)
        raise ValueError("V2 内核尚未发布到本节点")
    parent = root / "bundles"
    folder = parent / version
    _trusted(parent, True)
    return verify_bundle(folder, version)


def verify_bundle(folder, version):
    """安装或加载前核对完整目录。@param folder 受信运行件路径。@param version 清单摘要。@return 路径与文件摘要表。"""
    _trusted(folder, True)
    manifest = _read(folder / "manifest.json")
    if manifest.get("abi") != ABI or sha256(canonical(manifest)).hexdigest() != version:
        raise ValueError("V2 内核清单摘要不匹配")
    files = manifest["files"]
    if not isinstance(files, dict) or not {"tui_source.py", "tui_session.py", "tui_direct.py"} <= files.keys():
        raise ValueError("V2 内核缺少运行模块")
    found = set()
    for path in folder.rglob("*"):
        if path.is_dir() and not path.is_symlink():
            _trusted(path, True)
            continue
        _trusted(path)
        rel = path.relative_to(folder).as_posix()
        if rel == "manifest.json":
            continue
        if rel not in files or sha256(path.read_bytes()).hexdigest() != files[rel]:
            raise ValueError("V2 内核运行文件摘要不匹配")
        found.add(rel)
    if found != set(files):
        raise ValueError("V2 内核制品不完整")
    return folder, files


def image_kernel():
    """核对账号镜像自带的同发行制品。@return 完整清单摘要及已验文件摘要表。"""
    version = sha256(canonical(_read(RELEASE_KERNEL / "manifest.json"))).hexdigest()
    _, files = verify_bundle(RELEASE_KERNEL, version)
    return version, files


def selection(root=None):
    """读取本节点新会话实际采用的内核选择。@param root 节点制品库。@return 当前及可回退版本。"""
    root = ROOT if root is None else root
    catalog = available(root)
    try:
        state = _read(root / "selection.json")
    except FileNotFoundError:
        state = {"active": catalog["default"], "previous": None, "revision": 0}
    if state["active"] not in catalog["versions"]:
        raise ValueError("当前 V2 内核未登记")
    return state


@contextmanager
def _locked(root=None):
    root = ROOT if root is None else root
    _trusted(root, True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def change(action, expected, target, *, root=None):
    """在同一节点原子切换或回退。@param action 操作。@param expected 原活动摘要。@param target 目标摘要。@param root 节点制品库。@return 实际选择。"""
    root = ROOT if root is None else root
    with _locked(root) as directory:
        before = selection(root)
        if action not in ("activate", "rollback"):
            raise ValueError("未知内核操作")
        if before["active"] == target:
            return before
        if before["active"] != expected or (action == "rollback" and before["previous"] != target):
            raise ValueError("内核选择已变化，请重新读取")
        return _activate(root, directory, before, target)


def _activate(root, directory, before, target):
    verify(target, root=root)
    after = {"active": target, "previous": before["active"], "revision": before["revision"] + 1}
    with NamedTemporaryFile(dir=root, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(canonical(after))
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.fsync(tmp.fileno())
            os.replace(name, root / "selection.json")
            os.fsync(directory)
        finally:
            name.unlink(missing_ok=True)
    return after
