"""为构建准备已核验的 AGY 1.5.20 / 1.6.1 官方执行体与双 V2 登记包。"""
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
from agy_auth import (
    CANDIDATE_161_BINARY, CANDIDATE_161_BYTES, CANDIDATE_161_SHA256, CANDIDATE_161_VERSION,
    CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_SHA256, CANDIDATE_VERSION, TUI_BACKEND,
)
from agy_kernel_release import (
    REGISTRATION_ARCHIVE, REGISTRATION_BYTES, REGISTRATION_IMAGE_PATH, REGISTRATION_KERNELS, REGISTRATION_SHA256,
)

CANDIDATE_ARCHIVE = 'agy_cli_linux_x64.tar.gz'
CANDIDATE_ARCHIVE_BYTES = 103733851
CANDIDATE_ARCHIVE_SHA256 = '7a29d559fed896471a846e067023eee84e4bed60654f1dd0c9e00f70671565eb'
CANDIDATE_URL = f'https://github.com/google-antigravity/antigravity-cli/releases/download/{CANDIDATE_VERSION}/{CANDIDATE_ARCHIVE}'
CANDIDATE_161_ARCHIVE_BYTES = 130971707
CANDIDATE_161_ARCHIVE_SHA256 = '773d7e6bdcd48d5d522e09ffa100b56d3247a95d570f41ad72fe4ce4dd2f963b'
CANDIDATE_161_URL = f'https://github.com/google-antigravity/antigravity-cli/releases/download/{CANDIDATE_161_VERSION}/{CANDIDATE_ARCHIVE}'
BLOCK = 1024 * 1024

def _candidate_spec(version: str) -> dict:
    """按调用时模块常量动态解析指定版本的官方归档和执行体身份，便于单测隔离覆写。
    @param version 目标版本（1.5.20 或 1.6.1）。@return 身份字典。
    """
    if version == CANDIDATE_VERSION:
        return {
            'binary': CANDIDATE_BINARY,
            'bytes': CANDIDATE_BYTES,
            'sha256': CANDIDATE_SHA256,
            'archive_bytes': CANDIDATE_ARCHIVE_BYTES,
            'archive_sha256': CANDIDATE_ARCHIVE_SHA256,
            'url': CANDIDATE_URL,
            'env_var': 'V3_AGY_NATIVE_CANDIDATE_ASSET',
        }
    if version == CANDIDATE_161_VERSION:
        return {
            'binary': CANDIDATE_161_BINARY,
            'bytes': CANDIDATE_161_BYTES,
            'sha256': CANDIDATE_161_SHA256,
            'archive_bytes': CANDIDATE_161_ARCHIVE_BYTES,
            'archive_sha256': CANDIDATE_161_ARCHIVE_SHA256,
            'url': CANDIDATE_161_URL,
            'env_var': 'V3_AGY_NATIVE_161_ASSET',
        }
    raise ValueError(f'AGY 候选版本不受支持：{version}')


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


def prepare_candidate(directory: Path, source: Path | None = None, *, version: str = CANDIDATE_VERSION) -> Path:
    """准备指定版本的官方 AGY 统一执行体。
    @param directory 私有输入目录。@param source 可选本地归档。@param version 目标版本（1.5.20 或 1.6.1）。
    @return 已核验的执行体路径。
    """
    spec = _candidate_spec(version)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / Path(spec['binary']).name
    with tempfile.TemporaryDirectory(prefix=f'.agy-candidate-{version}-', dir=directory) as temporary:
        root = Path(temporary)
        if source is None:
            source = root / CANDIDATE_ARCHIVE
            _download(spec['url'], source, spec['archive_bytes'])
        _regular(source, spec['archive_bytes'])
        binary = root / 'image'
        # 先校验归档，再从同一文件句柄读取唯一普通成员。
        with source.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != spec['archive_sha256']:
                raise ValueError(f'AGY {version} 官方归档摘要不符')
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode='r:gz') as archive:
                members = archive.getmembers()
                if (len(members) != 1 or not members[0].isfile()
                        or members[0].name != 'antigravity' or members[0].size != spec['bytes']):
                    raise ValueError(f'AGY {version} 官方归档成员不符')
                with archive.extractfile(members[0]) as executable, binary.open('xb') as output:
                    os.chmod(binary, 0o600)
                    shutil.copyfileobj(executable, output, BLOCK)
        _regular(binary, spec['bytes'])
        with binary.open('rb') as executable:
            if hashlib.file_digest(executable, 'sha256').hexdigest() != spec['sha256']:
                raise ValueError(f'AGY {version} 官方执行体摘要不符')
        binary.chmod(0o755)
        os.replace(binary, target)
    return target.resolve()


def _copy_tui_source(source: Path, target: Path, descriptor: dict) -> None:
    """复制共享 V2 Python 源码并写入目标版本的 adapter.json。
    @param source 共享 agy_runtime 源码目录。@param target 临时拷贝目录。@param descriptor 目标 adapter.json 对象。
    @return 无。
    """
    target.mkdir(parents=True, mode=0o755)
    for item in sorted(source.glob('*.py')):
        shutil.copyfile(item, target / item.name)
    (target / 'adapter.json').write_text(json.dumps(descriptor, sort_keys=True, separators=(',', ':')) + '\n')


def prepare_registration(repo: Path, directory: Path) -> Path:
    """用共享 V2 源码重建已核验的 1.5.20 + 1.6.1 双 V2 登记包。
    @param repo 当前源码根。@param directory 输出目录。@return 已核验归档路径。
    """
    from agy_kernel import KERNEL_FOLDER, stage

    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    target = directory / REGISTRATION_ARCHIVE
    with tempfile.TemporaryDirectory(prefix='.agy-registration-', dir=directory) as temporary:
        root = Path(temporary).resolve()
        source = repo / 'agy-candidates' / 'tui-1.5.20' / 'services/orchestrator/agy_runtime'
        sender = root / 'sender'
        sender.mkdir(mode=0o700)
        v1520 = root / 'src-1520'
        v161 = root / 'src-161'
        # 1.5.20-v2 沿用无 source_version 的 adapter.json 以完全兼容历史已登记目录；1.6.1-v2 显式声明目标版本。
        _copy_tui_source(source, v1520, {'backend': TUI_BACKEND})
        _copy_tui_source(source, v161, {'backend': TUI_BACKEND, 'source_version': CANDIDATE_161_VERSION})
        identifiers = (stage(v1520, sender), stage(v161, sender))
        if identifiers != REGISTRATION_KERNELS:
            raise ValueError(f'AGY V2 登记身份不符，请核对发行源码与编译工具：{identifiers}')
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
                raise ValueError('AGY V2 登记归档摘要不符')
        archive.chmod(0o644)
        os.replace(archive, target)
    return target.resolve()


def main() -> None:
    """执行 AGY 1.5.20 / 1.6.1 官方执行体与双 V2 登记包准备。@return 无；校验失败保持非零退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    candidate = commands.add_parser('prepare-candidate')
    candidate.add_argument('--directory', type=Path, required=True)
    candidate.add_argument('--source', type=Path)
    candidate.add_argument('--version', choices=(CANDIDATE_VERSION, CANDIDATE_161_VERSION, 'all'),
                           default=CANDIDATE_VERSION)
    registration = commands.add_parser('prepare-registration')
    registration.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'prepare-registration':
        archive = prepare_registration(REPO, args.directory)
        print(json.dumps({'path': str(archive), 'sha256': REGISTRATION_SHA256}))
        return
    if args.version == 'all' and args.source is not None:
        raise ValueError('--version all 不支持传入单一 --source 归档')
    versions = (CANDIDATE_VERSION, CANDIDATE_161_VERSION) if args.version == 'all' else (args.version,)
    prepared = {}
    for version in versions:
        binary = prepare_candidate(args.directory, args.source, version=version)
        spec = _candidate_spec(version)
        if os.environ.get('GITHUB_ENV'):
            if '\n' in str(binary) or '\r' in str(binary):
                raise ValueError('AGY构建输入路径无效')
            with Path(os.environ['GITHUB_ENV']).open('a') as stream:
                stream.write(spec['env_var'] + '=' + str(binary) + '\n')
        prepared[version] = {'path': str(binary), 'sha256': spec['sha256']}
    if len(versions) == 1:
        version = versions[0]
        print(json.dumps({'prepared': True, 'source': 'official_candidate', 'version': version,
                          'sha256': prepared[version]['sha256']}))
    else:
        print(json.dumps({'prepared': True, 'source': 'official_candidates', 'versions': prepared}))


if __name__ == '__main__':
    main()
