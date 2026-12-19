"""为构建准备已核验的 AGY 1.5.20 官方执行体与单 V2 登记包。"""
import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

from source_layout import source_path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(source_path(REPO, 'orchestrator')))
from agy_auth import CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_SHA256, CANDIDATE_VERSION
from agy_kernel_release import (
    REGISTRATION_ARCHIVE, REGISTRATION_BYTES, REGISTRATION_IMAGE_PATH, REGISTRATION_KERNELS, REGISTRATION_SHA256,
)

CANDIDATE_ARCHIVE = 'agy_cli_linux_x64.tar.gz'
CANDIDATE_ARCHIVE_BYTES = 103733851
CANDIDATE_ARCHIVE_SHA256 = '7a29d559fed896471a846e067023eee84e4bed60654f1dd0c9e00f70671565eb'
CANDIDATE_URL = f'https://github.com/google-antigravity/antigravity-cli/releases/download/{CANDIDATE_VERSION}/{CANDIDATE_ARCHIVE}'
BLOCK = 1024 * 1024


def _download(url: str, archive: Path, limit: int) -> None:
    """流式下载固定制品。@param url 分发地址。@param archive 私有目标。@param limit 固定归档长度。@return 无。"""
    with urlopen(url, timeout=60) as response, archive.open('xb') as output:
        os.chmod(archive, 0o600)
        count = 0
        while block := response.read(BLOCK):
            count += len(block)
            if count > limit:
                raise ValueError('AGY处理产物下载超过固定长度')
            output.write(block)


def _regular(path: Path, size: int) -> None:
    """校验路径为普通文件且长度精确匹配。@param path 目标文件。@param size 期望字节数。@return 无。"""
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != size:
        raise ValueError('AGY处理产物的文件类型或长度不符')


def prepare_candidate(directory: Path, source: Path | None = None) -> Path:
    """准备官方 1.5.20 统一执行体。@param directory 私有输入目录。@param source 可选归档。@return 已核验的执行体路径。"""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / Path(CANDIDATE_BINARY).name
    with tempfile.TemporaryDirectory(prefix='.agy-candidate-', dir=directory) as temporary:
        root = Path(temporary)
        if source is None:
            source = root / CANDIDATE_ARCHIVE
            _download(CANDIDATE_URL, source, CANDIDATE_ARCHIVE_BYTES)
        _regular(source, CANDIDATE_ARCHIVE_BYTES)
        binary = root / 'image'
        # 先校验归档，再从同一文件句柄读取唯一普通成员。
        with source.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != CANDIDATE_ARCHIVE_SHA256:
                raise ValueError('AGY 1.5.20 官方归档摘要不符')
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode='r:gz') as archive:
                members = archive.getmembers()
                if (len(members) != 1 or not members[0].isfile()
                        or members[0].name != 'antigravity' or members[0].size != CANDIDATE_BYTES):
                    raise ValueError('AGY 1.5.20 官方归档成员不符')
                with archive.extractfile(members[0]) as executable, binary.open('xb') as output:
                    os.chmod(binary, 0o600)
                    shutil.copyfileobj(executable, output, BLOCK)
        _regular(binary, CANDIDATE_BYTES)
        with binary.open('rb') as executable:
            if hashlib.file_digest(executable, 'sha256').hexdigest() != CANDIDATE_SHA256:
                raise ValueError('AGY 1.5.20 官方执行体摘要不符')
        binary.chmod(0o755)
        os.replace(binary, target)
    return target.resolve()


def prepare_registration(repo: Path, directory: Path) -> Path:
    """用同批源码重建已核验的单 V2 登记包。@param repo 当前源码根。@param directory 输出目录。@return 已核验归档路径。"""
    from agy_kernel import KERNEL_FOLDER, stage

    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    target = directory / REGISTRATION_ARCHIVE
    with tempfile.TemporaryDirectory(prefix='.agy-registration-', dir=directory) as temporary:
        root = Path(temporary).resolve()
        sources = repo / 'agy-candidates'
        package = 'services/orchestrator/agy_runtime'
        sender = root / 'sender'
        sender.mkdir(mode=0o700)
        identifiers = (stage(sources / 'tui-1.5.20' / package, sender),)
        if identifiers != REGISTRATION_KERNELS:
            raise ValueError(f'AGY 1.5.20 登记身份不符，请核对发行源码与编译工具：{identifiers}')
        archive = root / REGISTRATION_ARCHIVE
        environment = {**os.environ, 'LC_ALL': 'C'}
        environment.pop('TAR_OPTIONS', None)
        environment.pop('GZIP', None)
        subprocess.run(['tar', '--format=gnu', '--sort=name', '--mtime=@0', '--owner=0', '--group=0',
            '--numeric-owner', '-C', str(sender / KERNEL_FOLDER), '-czf', str(archive), *identifiers],
            env=environment, check=True)
        _regular(archive, REGISTRATION_BYTES)
        with archive.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != REGISTRATION_SHA256:
                raise ValueError('AGY 1.5.20 登记归档摘要不符')
        archive.chmod(0o644)
        os.replace(archive, target)
    return target.resolve()


def main() -> None:
    """执行 AGY 1.5.20 官方执行体与单 V2 登记包准备。@return 无；校验失败保持非零退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    candidate = commands.add_parser('prepare-candidate')
    candidate.add_argument('--directory', type=Path, required=True)
    candidate.add_argument('--source', type=Path)
    registration = commands.add_parser('prepare-registration')
    registration.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'prepare-registration':
        archive = prepare_registration(REPO, args.directory)
        print(json.dumps({'path': str(archive), 'sha256': REGISTRATION_SHA256}))
        return
    binary = prepare_candidate(args.directory, args.source)
    if os.environ.get('GITHUB_ENV'):
        if '\n' in str(binary) or '\r' in str(binary):
            raise ValueError('AGY构建输入路径无效')
        with Path(os.environ['GITHUB_ENV']).open('a') as stream:
            stream.write('V3_AGY_NATIVE_CANDIDATE_ASSET=' + str(binary) + '\n')
    print(json.dumps({'prepared': True, 'source': 'official_candidate', 'sha256': CANDIDATE_SHA256}))


if __name__ == '__main__':
    main()
