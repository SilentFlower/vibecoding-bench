"""登记、核验并切换单个反重力环境的请求内核。"""
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from pathlib import Path

from agy_auth import (
    BINARY, CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_LABEL, CANDIDATE_SHA256, CANDIDATE_VERSION, SOURCE_BYTES,
    TUI_BACKEND,
)
from agy_runtime.storage import SOURCE_SHA, digest
from runtime_files import atomic_json, directory_fd

PLATFORM_ROOT = '/opt/v3/python'
KERNEL_FOLDER = 'agy-kernels'
MOUNT_PREFIX = '/run/v3/' + KERNEL_FOLDER + '/'
IDENTIFIER = re.compile(r'[0-9a-f]{64}')
FILE_NAME = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}')
REQUIRED_MODULES = ('__init__.py', 'kernel.py', 'supervisor.py', 'storage.py')
EXECUTABLES = ('observer-c', 'relocation_reclaim.so')
EXECUTABLE_PATHS = tuple('resources/' + name for name in EXECUTABLES)
MAX_BUNDLE_BYTES = 64 * 1024 ** 2
NATIVE_SOURCES = {SOURCE_SHA: ('1.5.9', SOURCE_BYTES, BINARY),
                  CANDIDATE_SHA256: (CANDIDATE_VERSION, CANDIDATE_BYTES, CANDIDATE_BINARY)}
TUI_MODULES = ('__init__.py', 'adapter.py', 'interactive.py', 'storage.py', 'tui_catalog.py', 'tui_supervisor.py')


def _ordinary(path, *, deployed=False, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or (deployed and (info.st_uid != os.geteuid() or info.st_mode & 0o022)):
        raise ValueError('候选内核文件类型或权限无效')
    return info


def _native_profile(value: dict) -> tuple[str, int, str]:
    """核对配套来源和可选版本字段。@param value 配套声明。@return 受信版本、长度和路径。"""
    source = value.get('source_sha256')
    profile = NATIVE_SOURCES.get(source) if isinstance(source, str) else None
    # 老清单沿用三字段身份。显式版本字段须成对出现并匹配固定长度。
    if profile is None or ('source_version' in value or 'source_bytes' in value) and (
            type(value.get('source_bytes')) is not int
            or (value.get('source_version'), value.get('source_bytes')) != profile[:2]):
        raise ValueError('候选内核与固定 AGY 执行体版本不匹配')
    return profile


def _inventory(package, *, deployed=False):
    resources = package / 'resources'
    _ordinary(package, deployed=deployed, directory=True)
    modules = sorted(package.glob('*.py'))
    descriptor = package / 'adapter.json'
    tui = descriptor.exists() or descriptor.is_symlink()
    if tui:
        if (_ordinary(descriptor, deployed=deployed).st_size > MAX_BUNDLE_BYTES
                or json.loads(descriptor.read_bytes()) != {'backend': TUI_BACKEND}
                or resources.exists() or resources.is_symlink()):
            raise ValueError('AGY V2 候选目录身份不符')
        required, entries = TUI_MODULES, [*modules, descriptor]
    else:
        _ordinary(resources, deployed=deployed, directory=True)
        required, entries = REQUIRED_MODULES, modules + sorted(resources.iterdir())
    if not set(required) <= {path.name for path in modules}:
        raise ValueError('候选内核缺少启动模块')
    files = {}
    total = 0
    for path in entries:
        info = _ordinary(path, deployed=deployed)
        total += info.st_size
        if total > MAX_BUNDLE_BYTES or not FILE_NAME.fullmatch(path.name):
            raise ValueError('候选内核超过制品范围或文件名无效')
        if path.suffix == '.py':
            try:
                compile(path.read_bytes(), str(path.relative_to(package)), 'exec')
            except SyntaxError:
                raise ValueError('候选内核模块语法无效：' + path.name) from None
        if deployed and path.parent == resources and path.name in EXECUTABLES and not info.st_mode & 0o111:
            raise ValueError('候选内核缺少执行权限')
        files[path.relative_to(package).as_posix()] = digest(path)
    if tui:
        return {'backend': TUI_BACKEND, 'protocol_version': 2, 'source_version': CANDIDATE_VERSION,
                'source_sha256': CANDIDATE_SHA256, 'files': files}
    admission = json.loads((resources / 'admission.json').read_bytes())
    expected = admission.get('resource_hashes', {}) if isinstance(admission, dict) else {}
    if (not isinstance(admission, dict)
            or not isinstance(expected, dict) or not all(name in expected for name in EXECUTABLE_PATHS)
            or any(name not in files or files[name] != value for name, value in expected.items())):
        raise ValueError('候选内核与固定 AGY 执行体或配套资源不匹配')
    _native_profile(admission)
    metadata = {'protocol_version': 1, 'source_sha256': admission['source_sha256'], 'files': files}
    if 'source_version' in admission:
        metadata.update(source_version=admission['source_version'], source_bytes=admission['source_bytes'])
    return metadata


def _identity(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _receipt(folder, *, verify=False):
    _ordinary(folder.parent, deployed=True, directory=True)
    _ordinary(folder, deployed=True, directory=True)
    path = folder / 'kernel.json'
    if _ordinary(path, deployed=True).st_size > MAX_BUNDLE_BYTES:
        raise ValueError('候选内核清单过大')
    value = json.loads(path.read_bytes())
    if (not isinstance(value, dict) or not isinstance(value.get('files'), dict)
            or _identity(value) != folder.name):
        raise ValueError('候选内核摘要失配，请重新准备制品')
    if 'backend' in value:
        if (set(value) != {'backend', 'protocol_version', 'source_version', 'source_sha256', 'files'}
                or value['backend'] != TUI_BACKEND or type(value['protocol_version']) is not int
                or value['protocol_version'] != 2 or value['source_version'] != CANDIDATE_VERSION
                or value['source_sha256'] != CANDIDATE_SHA256):
            raise ValueError('AGY V2 登记版本失配')
    else:
        if type(value.get('protocol_version')) is not int or value['protocol_version'] != 1:
            raise ValueError('AGY V1 登记协议失配')
        _native_profile(value)
    if verify and _inventory(folder / 'agy_runtime', deployed=True) != value:
        raise ValueError('候选内核摘要失配，请重新准备制品')
    return value


def stage(source: Path, sender: Path) -> str:
    """把已构建的包原子放入目标发送器的只读配置目录。@param source AGY 包。@param sender 目标发送器配置目录。@return 候选包摘要。"""
    metadata = _inventory(source)
    identifier = _identity(metadata)
    parent = sender / KERNEL_FOLDER
    os.close(directory_fd(sender))
    parent.mkdir(exist_ok=True, mode=0o755)
    _ordinary(parent, deployed=True, directory=True)
    parent.chmod(0o755)
    target = parent / identifier
    if target.exists() or target.is_symlink():
        _receipt(target, verify=True)
        return identifier
    with tempfile.TemporaryDirectory(prefix='.stage-', dir=parent) as temporary:
        folder = Path(temporary) / identifier
        package = folder / 'agy_runtime'
        package.mkdir(parents=True, mode=0o755)
        directories = [package, folder]
        if 'backend' not in metadata:
            (package / 'resources').mkdir(mode=0o755)
            directories.insert(0, package / 'resources')
        for directory in directories:
            directory.chmod(0o755)
        for name in metadata['files']:
            path = package / name
            shutil.copyfile(source / name, path)
            path.chmod(0o555 if name in EXECUTABLE_PATHS else 0o444)
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
        atomic_json(folder / 'kernel.json', metadata, 0o444)
        _receipt(folder, verify=True)
        for directory in directories:
            descriptor = directory_fd(directory)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        try:
            folder.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            _receipt(target, verify=True)
        descriptor = directory_fd(parent)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return identifier


def kernel_id(path: str) -> str | None:
    """解出固定目录代表的候选身份。@param path 发送器配置路径。@return 摘要或内置版标志。"""
    if path == PLATFORM_ROOT:
        return None
    if isinstance(path, str) and path.startswith(MOUNT_PREFIX) and IDENTIFIER.fullmatch(path[len(MOUNT_PREFIX):]):
        return path[len(MOUNT_PREFIX):]
    raise ValueError('环境的反重力内核位置无效')


def module_root(identifier: str | None) -> str:
    """把候选身份映射为发送器内的固定路径。@param identifier 候选摘要。@return 模块根。"""
    return MOUNT_PREFIX + identifier if identifier else PLATFORM_ROOT


def work_root(identifier: str | None) -> str:
    """隔离候选的启动残留，允许恢复已就绪的内置内核。@param identifier 候选摘要。@return 该版本工作根。"""
    return '/native/agy/kernels/' + identifier if identifier else '/native/agy'


def configured_paths(agy: dict, identifier: str | None, metadata: dict | None, labels: dict) -> dict:
    """将登记版本绑定到发送器固定路径。@param agy 基础配置。@param identifier 登记摘要。@param metadata 已核对清单。@param labels 目标镜像标签。@return 同版发送配置。"""
    metadata = metadata or {}
    source = metadata.get('source_sha256', SOURCE_SHA)
    backend = metadata.get('backend', 'agy')
    if source == CANDIDATE_SHA256 and backend not in (labels.get(CANDIDATE_LABEL) or '').split(','):
        raise ValueError('目标发送器镜像未声明所选 1.5.20 内核能力')
    result = {key: value for key, value in agy.items() if key not in ('backend', 'adapter_revision', 'tui_catalog')}
    result.update(source_sha256=source, binary_path=NATIVE_SOURCES[source][2],
                  module_root=module_root(identifier), work_root=work_root(identifier),
                  protocol_version=metadata.get('protocol_version', 1))
    if backend == TUI_BACKEND:
        result.update(backend=backend, adapter_revision=identifier)
    return result


def selection(runtime, row: dict, *, release: str | None = None) -> str | None:
    """读取持久配置，更新到另一平台批次时采用内置版本。@param runtime 运行时。@param row 环境记录。@param release 目标镜像批次。@return 所选候选摘要。"""
    try:
        config = runtime.read_sender_configuration(row)
    except FileNotFoundError:
        return None
    if release is not None and config.get('binding', {}).get('release_id') != release:
        return None
    options = config.get('agy')
    if not isinstance(options, dict):
        raise ValueError('发送器的反重力内核配置缺失')
    return kernel_id(options.get('module_root', PLATFORM_ROOT))


def catalog(runtime, row: dict) -> dict:
    """列出已准备到此环境的候选。@param runtime 运行时。@param row 环境记录。@return 选择、代次和候选摘要。"""
    parent = runtime._root(row) / 'runtime/sender' / KERNEL_FOLDER
    current = selection(runtime, row)
    candidates = {}
    if parent.exists() or parent.is_symlink():
        _ordinary(parent, deployed=True, directory=True)
        for folder in sorted(parent.iterdir()):
            if IDENTIFIER.fullmatch(folder.name):
                try:
                    metadata = _receipt(folder)
                except (ValueError, OSError):
                    continue
                candidates[folder.name] = {'backend': metadata.get('backend', 'agy'),
                    'source_version': NATIVE_SOURCES[metadata['source_sha256']][0]}
    return {'generation': row['generation'], 'kernel': current, 'candidates': list(candidates),
        'candidate_implementations': candidates,
        'tool_continuation_supported': supports_tool_continuation(runtime, row, current)}


def supports_tool_continuation(runtime, row: dict, kernel: str | None, labels: dict | None = None) -> bool:
    """核对发送镜像与所选内核的工具收口证据协议。

    @param runtime 当前环境所属运行时。
    @param row 已核对的环境行。
    @param kernel 候选摘要，内置内核为空。
    @param labels 已核对镜像的可选标签。
    @return 发送器和内核同时支持历史接续时为真。
    """
    if labels is None:
        labels = _image_labels(runtime, row)
    if labels.get('vibebench.agy-tool-continuation-protocol') != '1':
        return False
    if kernel is None:
        return True
    folder = runtime._root(row) / 'runtime/sender' / KERNEL_FOLDER / kernel
    marker = _receipt(folder)['files'].get('resources/tool-continuation-protocol.json')
    return marker == hashlib.sha256(b'1\n').hexdigest()


def _image_labels(runtime, row: dict) -> dict:
    """读取环境目标镜像能力。@param runtime 环境运行时。@param row 环境行。@return 镜像标签。"""
    from account_isolation import role_container

    image = (role_container(runtime, row, 'sender').image if row.get('sender_container_id')
             else runtime.client.images.get(runtime.image))
    config = image.attrs.get('Config') if isinstance(image.attrs, dict) else None
    return (config.get('Labels') or {}) if isinstance(config, dict) else {}


def candidate_receipt(root: Path, identifier: str, *, verify: bool = False) -> dict:
    """读取候选身份。@param root 环境根。@param identifier 候选摘要。@param verify 是否核对实际文件。@return 候选清单。"""
    if not IDENTIFIER.fullmatch(identifier):
        raise ValueError('AGY 内核制品标识无效')
    return _receipt(root / 'runtime/sender' / KERNEL_FOLDER / identifier, verify=verify)


def verify_candidate(root: Path, identifier: str) -> None:
    """校验选中候选的实际字节。@param root 环境根。@param identifier 候选摘要。@return 无。"""
    candidate_receipt(root, identifier, verify=True)


def _probe_running(sender, options: dict) -> None:
    """检查已登记模块和实际执行体。@param sender 当前发送器。@param options 配套配置。@return 无。"""
    path = options['module_root']
    args = [path]
    if options.get('backend') == TUI_BACKEND:
        probe = ('import sys; from agy_runtime import interactive, storage, tui_catalog, tui_supervisor; '
                 'from agy_runtime.adapter import installed_revision; from pyte import ByteStream, Screen; '
                 'installed_revision(sys.argv[2], sys.argv[3], '
                 '(interactive.__file__, storage.__file__, tui_catalog.__file__, tui_supervisor.__file__)); '
                 'ByteStream(Screen(4, 2)).feed(b"ok")')
        args.extend((options['adapter_revision'], TUI_BACKEND))
    else:
        probe = ('import sys; from pathlib import Path; from agy_runtime import kernel, supervisor, storage; '
                 'from PIL import Image; assert Path(storage.__file__).parent == Path(sys.argv[1]) / "agy_runtime"; '
                 'storage.verify_resources()')
    if options['source_sha256'] == CANDIDATE_SHA256:
        probe += ('\nfrom hashlib import file_digest\nfrom pathlib import Path\nbinary = Path(sys.argv[-3])'
                  '\nassert binary.is_file() and binary.stat().st_size == int(sys.argv[-2])'
                  '\nwith binary.open("rb") as stream:\n    assert file_digest(stream, "sha256").hexdigest() == sys.argv[-1]')
        args.extend((CANDIDATE_BINARY, str(CANDIDATE_BYTES), CANDIDATE_SHA256))
    result = sender.exec_run(['timeout', '20s', 'env', 'PYTHONPATH=' + path + ':' + PLATFORM_ROOT
        + ':/usr/local/bin', 'python3', '-P', '-c', probe, *args], user='1001:1001')
    if result.exit_code:
        raise ValueError('候选包未通过目标发送器的启动检查，保留当前内核')


def activate(runtime, row: dict, change: dict, running_sender) -> dict:
    """在环境锁和网关排空许可内热切换。@param runtime 运行时。@param row 最新环境记录。@param change 前端冻结选择。@param running_sender 当前发送器或空。@return 更新后的选择。"""
    if (set(change) != {'expected_generation', 'expected_kernel', 'kernel'}
            or type(change['expected_generation']) is not int or change['expected_generation'] != row['generation']):
        raise ValueError('环境代次已变化，请刷新后重试')
    current = selection(runtime, row)
    if change['expected_kernel'] != current:
        raise ValueError('内核已变化，请刷新后重试')
    target = change['kernel']
    if target is not None and (type(target) is not str or not IDENTIFIER.fullmatch(target)):
        raise ValueError('候选内核摘要无效')
    if target == current:
        return catalog(runtime, row)
    metadata = None
    if target is not None:
        try:
            metadata = candidate_receipt(runtime._root(row), target, verify=True)
        except (ValueError, OSError):
            raise ValueError('当前环境的候选内核不存在或校验失败') from None
    candidate = metadata is not None and metadata['source_sha256'] == CANDIDATE_SHA256
    labels = _image_labels(runtime, row) if candidate else {}
    owner = 'maintenance:' + uuid.uuid4().hex
    lease_path = f"/admin/runtime/accounts/{row['gateway_account_id']}/lease"
    lease = runtime.gateway._request('POST', lease_path, {'operation': 'prepare', 'owner': owner})
    proof = lease.get('lease')
    if not isinstance(proof, dict) or proof.get('owner') != owner or not proof.get('generation'):
        raise ValueError('当前环境维护许可未就绪')
    control = {'owner': owner, 'generation': proof['generation']}
    try:
        if lease.get('active') or lease.get('waiting') or runtime._running_sender_active(row):
            raise ValueError('当前环境仍有请求或工具结果待处理')
        claimed = runtime.gateway._request('POST', lease_path, {'operation': 'claim', **control}).get('lease')
        if not isinstance(claimed, dict) or claimed.get('phase') != 'claimed' or any(claimed.get(key) != value for key, value in control.items()):
            raise ValueError('当前环境维护许可未取得')
        if target is not None and running_sender is not None:
            _probe_running(running_sender, configured_paths({}, target, metadata, labels))
            runtime.gateway._request('POST', lease_path, {'operation': 'heartbeat', **control})
        config = runtime.read_sender_configuration(row)
        binding = config['binding']
        if (binding['environment_id'] != row['environment_id'] or binding['account_id'] != row['gateway_account_id']
                or binding['generation'] != row['generation'] or kernel_id(config['agy']['module_root']) != current):
            raise ValueError('发送器归属或当前内核已变化，请刷新')
        config['agy'] = configured_paths(config['agy'], target, metadata, labels)
        runtime._write_sender_config(row, config)
    finally:
        runtime.gateway._request('POST', lease_path, {'operation': 'release', **control})
    return catalog(runtime, row)
