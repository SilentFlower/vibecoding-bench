"""复用固定的 AGY 已处理执行映像，为构建准备可核验的输入。"""
import argparse
import hashlib
import json
import lzma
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
from agy_auth import CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_SHA256, CANDIDATE_VERSION, SOURCE_BYTES, SOURCE_SHA256

TAG = 'agy-runtime-1.5.9-v1'
ASSET = 'agy-execution-linux-x64.xz'
ARCHIVE_BYTES = 80922084
ARCHIVE_SHA256 = '22ade718c0914d0a7ea14cac1e1575a78e0c8a7b337f49f3ff5c729291f7cfea'
URL = f'https://github.com/SilentFlower/vibecoding-bench/releases/download/{TAG}/{ASSET}'
CANDIDATE_ARCHIVE = 'agy_cli_linux_x64.tar.gz'
CANDIDATE_ARCHIVE_BYTES = 103733851
CANDIDATE_ARCHIVE_SHA256 = '7a29d559fed896471a846e067023eee84e4bed60654f1dd0c9e00f70671565eb'
CANDIDATE_URL = f'https://github.com/google-antigravity/antigravity-cli/releases/download/{CANDIDATE_VERSION}/{CANDIDATE_ARCHIVE}'
REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 251553
REGISTRATION_SHA256 = 'c467553af56e8d1866f8191f78b82b5353661e063e4af4afeeb0645f0627c468'
REGISTRATION_KERNELS = (
    '0cb31c82bccbe260862311e25bf4c2bad8d8ef49d920c43de1572285754320c5',
    'c5288c9236739ca124df631665dd6cae6aa1fcf767f07a983a0df91e998619df',
)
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
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != size:
        raise ValueError('AGY处理产物的文件类型或长度不符')


def _decode(archive: Path, output: Path) -> None:
    _regular(archive, ARCHIVE_BYTES)
    compressed, image = hashlib.sha256(), hashlib.sha256()
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=512 * 1024 ** 2)
    total, packed = 0, 0
    with archive.open('rb') as source, output.open('xb') as target:
        os.chmod(output, 0o600)
        while block := source.read(BLOCK):
            packed += len(block)
            if packed > ARCHIVE_BYTES or decoder.eof:
                raise ValueError('AGY处理产物包含超量或尾随内容')
            compressed.update(block)
            while True:
                decoded = decoder.decompress(block, max_length=BLOCK)
                block = b''
                total += len(decoded)
                if total > SOURCE_BYTES:
                    raise ValueError('AGY执行映像超过固定长度')
                image.update(decoded)
                target.write(decoded)
                if decoder.eof:
                    if decoder.unused_data:
                        raise ValueError('AGY处理产物包含尾随内容')
                    break
                if decoder.needs_input:
                    break
        if (not decoder.eof or packed != ARCHIVE_BYTES or total != SOURCE_BYTES
                or compressed.hexdigest() != ARCHIVE_SHA256 or image.hexdigest() != SOURCE_SHA256):
            raise ValueError('AGY处理产物或执行映像身份不符')
        target.flush()
        os.fsync(target.fileno())
    output.chmod(0o755)


def artifact_manifest() -> dict:
    """返回固定处理产物的双层身份。@return 仅包含分发与执行映像元数据。"""
    return {'schema_version': 1, 'source_version': '1.5.9',
        'archive': {'name': ASSET, 'bytes': ARCHIVE_BYTES, 'sha256': ARCHIVE_SHA256},
        'image': {'bytes': SOURCE_BYTES, 'sha256': SOURCE_SHA256}}


def export_artifact(source: Path, output: Path) -> dict:
    """独占导出已核验附件。@param source 现有XZ处理产物。@param output 全新附件目录。@return 固定身份清单。"""
    if output.exists() or output.is_symlink():
        raise ValueError('AGY附件目录已存在')
    _regular(source, ARCHIVE_BYTES)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.agy-export-', dir=output.parent) as temporary:
        root = Path(temporary)
        staged = root / 'complete'
        staged.mkdir(mode=0o700)
        shutil.copyfile(source, staged / ASSET)
        _decode(staged / ASSET, root / 'verified-image')
        value = artifact_manifest()
        (staged / 'agy-artifact.json').write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
        os.rename(staged, output)
    return value


def prepare(directory: Path, source: Path | None = None) -> Path:
    """从现有处理产物或自有缓存准备镜像输入。@param directory 构建私有目录。@param source 可选现有XZ。@return 已核验执行体路径。"""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / 'agy-1.5.9'
    if source is None and (target.exists() or target.is_symlink()):
        _regular(target, SOURCE_BYTES)
        with target.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != SOURCE_SHA256:
                raise ValueError('AGY构建输入缓存身份不符')
        target.chmod(0o755)
        return target.resolve()
    cached = directory / ASSET
    with tempfile.TemporaryDirectory(prefix='.agy-prepare-', dir=directory) as temporary:
        root = Path(temporary)
        archive = source if source is not None else cached
        downloaded = source is None and not (cached.exists() or cached.is_symlink())
        if downloaded:
            archive = root / ASSET
            _download(URL, archive, ARCHIVE_BYTES)
        binary = root / 'image'
        _decode(archive, binary)
        # 两层身份均成功后发布缓存，下载中断和解码失败只留下临时文件。
        if downloaded:
            os.replace(archive, cached)
        os.replace(binary, target)
    return target.resolve()


def prepare_candidate(directory: Path, source: Path | None = None) -> Path:
    """准备官方 1.5.20 候选。@param directory 私有输入目录。@param source 可选归档。@return 已核验的执行体。"""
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
    """用同批源码重建两个已核验的登记包。@param repo 当前源码根。@param directory 输出目录。@return 已核验归档路径。"""
    from agy_kernel import KERNEL_FOLDER, stage

    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    target = directory / REGISTRATION_ARCHIVE
    with tempfile.TemporaryDirectory(prefix='.agy-registration-', dir=directory) as temporary:
        root = Path(temporary).resolve()
        sources = repo / 'agy-candidates'
        package = 'services/orchestrator/agy_runtime'
        native = root / 'source/agy_runtime'
        shutil.copytree(sources / 'native-1.5.20' / package, native)
        # 在私有副本编译，确保资源构建器来自候选包本身。
        subprocess.run([sys.executable, '-B', '-P', '-m', 'agy_runtime.build', '--root', str(native)],
            cwd=native.parent, env={**os.environ, 'PYTHONPATH': str(native.parent)}, check=True)
        sender = root / 'sender'
        sender.mkdir(mode=0o700)
        identifiers = (stage(native, sender), stage(sources / 'tui-1.5.20' / package, sender))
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
    """执行处理产物导出或CI准备。@return 无；校验失败保持非零退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    export = commands.add_parser('export')
    export.add_argument('--source', type=Path, required=True)
    export.add_argument('--output', type=Path, required=True)
    build = commands.add_parser('prepare')
    build.add_argument('--directory', type=Path, required=True)
    build.add_argument('--source', type=Path)
    candidate = commands.add_parser('prepare-candidate')
    candidate.add_argument('--directory', type=Path, required=True)
    candidate.add_argument('--source', type=Path)
    registration = commands.add_parser('prepare-registration')
    registration.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'export':
        print(json.dumps(export_artifact(args.source, args.output), ensure_ascii=False))
        return
    if args.action == 'prepare-registration':
        archive = prepare_registration(REPO, args.directory)
        print(json.dumps({'path': str(archive), 'sha256': REGISTRATION_SHA256}))
        return
    if args.action == 'prepare-candidate':
        binary = prepare_candidate(args.directory, args.source)
        key, source, digest = 'V3_AGY_NATIVE_CANDIDATE_ASSET', 'official_candidate', CANDIDATE_SHA256
    else:
        binary = prepare(args.directory, args.source)
        key, source, digest = 'V3_AGY_AUTH_ASSET', 'processed_artifact', SOURCE_SHA256
    if os.environ.get('GITHUB_ENV'):
        if '\n' in str(binary) or '\r' in str(binary):
            raise ValueError('AGY构建输入路径无效')
        with Path(os.environ['GITHUB_ENV']).open('a') as stream:
            stream.write(key + '=' + str(binary) + '\n')
    print(json.dumps({'prepared': True, 'source': source, 'sha256': digest}))


if __name__ == '__main__':
    main()
