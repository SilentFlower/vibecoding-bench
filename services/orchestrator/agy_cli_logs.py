"""在清理 AGY 工作区之前归档原厂 CLI 日志，按天数和总量滚动保留。"""
import gzip
import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

ARCHIVE_FOLDER = 'runtime/agy-cli-logs'
SOURCE_FOLDERS = ('runtime/native/agy', 'runtime/native/agy-tui-sessions')
LOG_PARENT = ('.gemini', 'antigravity-cli', 'log')
RETENTION_DAYS = 7
RETENTION_BYTES = 256 * 1024 ** 2
SOURCE_LIMIT = 64 * 1024 ** 2
LINE_LIMIT = 64 * 1024
# 原厂每秒写多行文件监视记录，占日志九成以上，对排查没有帮助。
NOISE = b'file_watcher.go:'


def _sources(root: Path):
    for name in SOURCE_FOLDERS:
        base = root / name
        if base.is_symlink() or not base.is_dir():
            continue
        # 工作区由原生进程控制，不跟随其中的目录链接。
        for folder, _, files in os.walk(base, followlinks=False):
            if Path(folder).parts[-3:] != LOG_PARENT:
                continue
            for file in files:
                if file.startswith('cli-') and file.endswith('.log'):
                    yield Path(folder) / file


def _private_file(path: Path, flags: int):
    return os.fdopen(os.open(path, flags | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'ab' if flags & os.O_APPEND else 'wb')


def _archive_one(path: Path, root: Path, target: Path) -> bool:
    # 宿主以 root 读取进程可写的目录，末级链接一律拒绝，避免把其他文件带进归档。
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            return False
        relative = path.relative_to(root).as_posix()
        folder = target / time.strftime('%Y%m%d', time.gmtime(info.st_mtime))
        folder.mkdir(mode=0o700, exist_ok=True)
        name = hashlib.sha256(relative.encode()).hexdigest()[:16] + '-' + path.name + '.gz'
        output = folder / name
        if output.exists():
            return False
        temporary = folder / ('.' + name + '.tmp')
        written = 0
        try:
            with _private_file(temporary, os.O_TRUNC) as raw, gzip.GzipFile(fileobj=raw, mode='wb') as archive:
                while line := source.readline(LINE_LIMIT):
                    written += len(line)
                    if written > SOURCE_LIMIT:
                        archive.write(b'[flower2api] log truncated at archive size limit\n')
                        break
                    if NOISE not in line:
                        archive.write(line)
            # 归档沿用原日志时间，总量滚动按日志实际先后删除。
            os.utime(temporary, (info.st_mtime, info.st_mtime))
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    with _private_file(folder / 'index.jsonl', os.O_APPEND) as index:
        index.write((json.dumps({'file': name, 'source': relative, 'bytes': info.st_size,
            'modified_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(info.st_mtime))}) + '\n').encode())
    return True


def _prune(target: Path) -> None:
    cutoff = time.strftime('%Y%m%d', time.gmtime(time.time() - RETENTION_DAYS * 86400))
    days = sorted(item for item in target.iterdir()
                  if item.is_dir() and not item.is_symlink() and len(item.name) == 8 and item.name.isdigit())
    kept = []
    for day in days:
        if day.name < cutoff:
            shutil.rmtree(day)
        else:
            kept.append(day)
    files = [(day.name, item.stat().st_mtime, item) for day in kept for item in day.glob('*.gz')]
    total = sum(item.stat().st_size for _, _, item in files)
    # 超出总量时先删最旧的，索引保留来源记录，便于知道哪些日志已滚出。
    for _, _, item in sorted(files, key=lambda entry: entry[:2]):
        if total <= RETENTION_BYTES:
            break
        total -= item.stat().st_size
        item.unlink()


def archive(root: Path) -> int:
    """把环境内全部原厂 CLI 日志去噪压缩后归档到工作区之外，并按保留策略清理旧归档。
    @param root 环境数据根，调用时原角色必须已经停止。@return 本次新归档的文件数。
    """
    target = root / ARCHIVE_FOLDER
    if target.is_symlink():
        raise OSError('AGY CLI 日志归档目录无效')
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    archived = 0
    for path in _sources(root):
        try:
            archived += _archive_one(path, root, target)
        except (OSError, ValueError):
            # 单个文件损坏或被替换时跳过，不影响其他日志和随后的工作区清理。
            continue
    _prune(target)
    return archived
