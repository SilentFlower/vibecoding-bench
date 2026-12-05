"""账号运行文件的安全目录访问与原子发布，供管理端和网络角色共用。"""
from __future__ import annotations

from collections.abc import Iterable
from ctypes import CDLL, c_char_p, c_int, c_uint, get_errno
import json
import os
import uuid
from pathlib import Path


ATOMIC_TEXT_PARTS_PROTOCOL = 1


def directory_fd(path: Path, create: bool = False) -> int:
    """逐级固定无链接目录，避免检查后被替换的路径进入文件操作。

    :param path: 受控目录。
    :param create: 是否创建缺少的目录。
    :return: 调用者负责关闭的目录描述符。
    """
    absolute = path.absolute()
    if '..' in absolute.parts:
        raise ValueError('账号文件路径不能包含上级目录')
    directory = os.open(absolute.anchor, os.O_DIRECTORY)
    try:
        for part in absolute.parts[1:]:
            if create:
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
            following = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = following
        return directory
    except Exception:
        os.close(directory)
        raise


def private_directory(path: Path) -> None:
    """创建当前服务私有目录，已有目录只核对权限和归属。

    :param path: 受控的精确目录，父级逐层拒绝链接。
    :return: None；未知权限或归属保持原状并拒绝使用。
    """
    parent = directory_fd(path.parent, create=True)
    try:
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        descriptor = os.open(path.name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            metadata = os.fstat(descriptor)
            if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
                raise ValueError('私有目录权限或归属无效')
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


def atomic_json(path: Path, value: dict, mode: int = 0o600) -> None:
    """原子保存受限 JSON。

    :param path: 目标路径。
    :param value: JSON 对象。
    :param mode: 文件权限。
    :return: None。
    """
    atomic_text(path, json.dumps(value, ensure_ascii=False), mode)


def _rename_at(directory: int, source: str, destination: str, flags: int) -> None:
    rename = CDLL(None, use_errno=True).renameat2
    rename.argtypes = (c_int, c_char_p, c_int, c_char_p, c_uint)
    rename.restype = c_int
    if rename(directory, os.fsencode(source), directory, os.fsencode(destination), flags) != 0:
        error = get_errno()
        raise OSError(error, os.strerror(error), destination)


def _rename_without_replace(directory: int, source: str, destination: str) -> None:
    # 账号容器使用 Linux 原子的 RENAME_NOREPLACE。断电或退出时目标文件也只有一条链接。
    _rename_at(directory, source, destination, 1)


def _exchange_files(directory: int, first: str, second: str) -> None:
    # RENAME_EXCHANGE 同时切换两个名称，主档路径始终有一份完整文件。
    _rename_at(directory, first, second, 2)


def _write_text_at(directory: int, name: str, value: str | Iterable[str], mode: int) -> None:
    """新建并同步临时文本文件，调用方负责发布或清理。
    @param directory 已固定的目录描述符。@param name 尚未使用的暂存名。
    @param value 按顺序写入的文本。@param mode 文件权限。@return 无。
    """
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         mode, dir_fd=directory)
    with os.fdopen(descriptor, 'w') as output:
        os.fchmod(output.fileno(), mode)
        if isinstance(value, str):
            output.write(value)
        else:
            # 大历史逐行写入同一临时文件，迭代失败仍由原发布边界保留旧档案。
            output.writelines(value)
        output.flush()
        os.fsync(output.fileno())


def atomic_text(path: Path, value: str | Iterable[str], mode: int = 0o600, *, replace: bool = True) -> None:
    """通过受控目录 fd 原子保存文本，供 JSON 和只读画像共同使用。

    :param path: 目标文件。
    :param value: 完整 UTF-8 文本或按顺序生成的文本片段。
    :param mode: 文件权限。
    :param replace: 是否允许替换已存在的文件。
    :return: None。
    """
    directory = directory_fd(path.parent, create=True)
    temporary = path.name + '.' + uuid.uuid4().hex
    try:
        # 目录逐级以 fd 固定；不能先检查链接、随后再沿可被业务进程替换的路径写入。
        _write_text_at(directory, temporary, value, mode)
        if replace:
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            _rename_without_replace(directory, temporary, path.name)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory)
