"""登记、核验并切换单个反重力环境的请求内核。"""
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

from agy_auth import (
    ACTIVE_TUI_SOURCES, ACTIVE_TUI_SOURCES_BY_SHA256,
    CANDIDATE_161_BINARY, CANDIDATE_161_BYTES, CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_161_VERSION,
    CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_SHA256, CANDIDATE_VERSION,
    KNOWN_TUI_SOURCES,
    LEGACY_BINARY, LEGACY_SOURCE_BYTES, LEGACY_SOURCE_SHA256, LEGACY_SOURCE_VERSION, TUI_BACKEND,
)
from account_update_identity import configured_release
from agy_kernel_release import (
    DEFAULT_KERNEL, PRESET_KERNELS, PRESET_VERSIONS, REGISTRATION_ARCHIVE, REGISTRATION_BYTES, REGISTRATION_IMAGE_PATH,
    REGISTRATION_SHA256, RETIRED_KERNEL_ERROR, RETIRED_PRESET,
)
from runtime_files import atomic_json, directory_fd, private_directory
from system_update_contract import safe_read

PLATFORM_ROOT = '/opt/v3/python'
KERNEL_FOLDER = 'agy-kernels'
MOUNT_PREFIX = '/run/v3/' + KERNEL_FOLDER + '/'
IDENTIFIER = re.compile(r'[0-9a-f]{64}')
FILE_NAME = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}')
REQUIRED_MODULES = ('__init__.py', 'kernel.py', 'supervisor.py', 'storage.py')
EXECUTABLES = ('observer-c', 'relocation_reclaim.so')
EXECUTABLE_PATHS = tuple('resources/' + name for name in EXECUTABLES)
MAX_BUNDLE_BYTES = 64 * 1024 ** 2
# 强制切换先给在途请求的收尾时间，再给中断后的连接回收时间。
FORCE_DRAIN_SECONDS = 30
FORCE_SETTLE_SECONDS = 60
NATIVE_SOURCES = {LEGACY_SOURCE_SHA256: (LEGACY_SOURCE_VERSION, LEGACY_SOURCE_BYTES, LEGACY_BINARY),
                  CANDIDATE_SHA256: (CANDIDATE_VERSION, CANDIDATE_BYTES, CANDIDATE_BINARY),
                  CANDIDATE_161_SHA256: (CANDIDATE_161_VERSION, CANDIDATE_161_BYTES, CANDIDATE_161_BINARY)}
TUI_MODULES = ('__init__.py', 'adapter.py', 'interactive.py', 'storage.py', 'tui_catalog.py', 'tui_supervisor.py')


def _digest(path: Path) -> str:
    """计算单个文件的 SHA-256 十六进制摘要。@param path 目标普通文件。@return 64 位小写摘要。"""
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class KernelBusy(ValueError):
    """当前账号仍在工作或由其他操作持有维护许可。"""


class _HotSwitchFallback(Exception):
    """当前发送器不满足免重启双监督器热切前提，需平滑回退既有排他租约切换路径。"""


def _hot_switch_supported(runtime, row: dict) -> bool:
    """探测运行中账号发送器是否声明支持 AGY 双监督器免重启热切核协议。
    @param runtime 所属节点运行时。@param row 当前账号环境记录。@return 支持热切协议时为真。
    """
    if not row.get('sender_container_id'):
        return False
    try:
        from docker.errors import DockerException

        from account_isolation import role_container

        sender = role_container(runtime, row, 'sender')
        sender.reload()
        if sender.status != 'running':
            return False
        status = runtime._sender_status(row, timeout=2)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, DockerException):
        return False
    agy = status.get('agy') if isinstance(status, dict) else None
    return isinstance(agy, dict) and agy.get('agy_hot_switch_protocol') == 1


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
    tui_version = None
    if tui:
        if (_ordinary(descriptor, deployed=deployed).st_size > MAX_BUNDLE_BYTES
                or resources.exists() or resources.is_symlink()):
            raise ValueError('AGY V2 候选目录身份不符')
        try:
            descriptor_data = json.loads(descriptor.read_bytes())
        except (OSError, ValueError) as error:
            raise ValueError('AGY V2 候选目录身份不符') from error
        if (not isinstance(descriptor_data, dict)
                or descriptor_data.get('backend') != TUI_BACKEND
                or set(descriptor_data) - {'backend', 'source_version'}):
            raise ValueError('AGY V2 候选目录身份不符')
        tui_version = descriptor_data.get('source_version', CANDIDATE_VERSION)
        if not isinstance(tui_version, str) or tui_version not in KNOWN_TUI_SOURCES:
            raise ValueError('AGY V2 候选目录目标版本不受支持')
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
        files[path.relative_to(package).as_posix()] = _digest(path)
    if tui:
        source_sha = KNOWN_TUI_SOURCES[tui_version][0]
        return {'backend': TUI_BACKEND, 'protocol_version': 2, 'source_version': tui_version,
                'source_sha256': source_sha, 'files': files}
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
        source_version = value.get('source_version')
        expected_source = KNOWN_TUI_SOURCES.get(source_version) if isinstance(source_version, str) else None
        if (set(value) != {'backend', 'protocol_version', 'source_version', 'source_sha256', 'files'}
                or value['backend'] != TUI_BACKEND or type(value['protocol_version']) is not int
                or value['protocol_version'] != 2 or expected_source is None
                or value['source_sha256'] != expected_source[0]):
            raise ValueError('AGY V2 登记版本失配')
    else:
        if type(value.get('protocol_version')) is not int or value['protocol_version'] != 1:
            raise ValueError('AGY V1 登记协议失配')
        _native_profile(value)
    if verify and _inventory(folder / 'agy_runtime', deployed=True) != value:
        raise ValueError('候选内核摘要失配，请重新准备制品')
    return value


def _is_active_kernel(metadata: dict | None) -> bool:
    """判断候选清单是否为现役 V2 请求内核（1.6.1）。@param metadata 候选清单。@return 现役 1.6.1 V2 时为真。"""
    if not isinstance(metadata, dict):
        return False
    source = metadata.get('source_sha256')
    profile = ACTIVE_TUI_SOURCES_BY_SHA256.get(source) if isinstance(source, str) else None
    return (profile is not None
            and metadata.get('source_version') == profile[0]
            and metadata.get('backend') == TUI_BACKEND
            and metadata.get('protocol_version') == 2)


def _is_active_implementation(identity: object) -> bool:
    """判断目录项中的候选实现是否为现役 V2。@param identity 候选身份字典。@return 现役 V2 时为真。"""
    return (isinstance(identity, dict)
            and identity.get('backend') == TUI_BACKEND
            and identity.get('source_version') in ACTIVE_TUI_SOURCES)


def filter_active_catalog(value: dict) -> dict:
    """在中央边界过滤旧版远端节点可能返回的退役 V1 候选，仅暴露现役 V2 候选。
    @param value 节点返回的原始内核目录。@return 过滤后的目录副本。
    """
    if not isinstance(value, dict):
        return value
    implementations = value.get('candidate_implementations')
    if not isinstance(implementations, dict):
        return value
    active = {key: identity for key, identity in implementations.items() if _is_active_implementation(identity)}
    candidates = [item for item in (value.get('candidates') or []) if item in active]
    return {**value, 'candidates': candidates, 'candidate_implementations': active,
            'tool_continuation_supported': False}


def stage(source: Path, sender: Path) -> str:
    """把已构建的包原子放入目标发送器的只读配置目录。@param source AGY 包。@param sender 目标发送器配置目录。@return 候选包摘要。"""
    metadata = _inventory(source)
    if not _is_active_kernel(metadata):
        raise ValueError(RETIRED_KERNEL_ERROR)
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
        for directory in directories:
            directory.chmod(0o755)
        for name in metadata['files']:
            path = package / name
            shutil.copyfile(source / name, path)
            path.chmod(0o444)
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
    """将登记版本绑定到发送器固定路径。
    @param agy 基础配置。
    @param identifier 登记摘要。
    @param metadata 已核对清单。
    @param labels 目标镜像标签。
    @return 同版发送配置。
    """
    if identifier is None or not _is_active_kernel(metadata):
        raise ValueError(RETIRED_KERNEL_ERROR)
    source = metadata['source_sha256']
    version, _, binary_path, label = ACTIVE_TUI_SOURCES_BY_SHA256[source]
    backend = metadata.get('backend', 'agy')
    if backend not in (labels.get(label) or '').split(','):
        raise ValueError(f'目标发送器镜像未声明所选 {version} 内核能力')
    result = {key: value for key, value in agy.items() if key not in ('backend', 'adapter_revision', 'tui_catalog')}
    result.update(source_sha256=source, binary_path=binary_path,
                  module_root=module_root(identifier), work_root=work_root(identifier),
                  protocol_version=metadata.get('protocol_version', 1))
    if backend == TUI_BACKEND:
        result.update(backend=backend, adapter_revision=identifier)
    return result


def selection(runtime, row: dict) -> str | None:
    """读取账号环境已保存的内核选择。@param runtime 运行时。@param row 环境记录。@return 所选候选摘要。"""
    try:
        config = runtime.read_sender_configuration(row)
    except FileNotFoundError:
        if row.get('sender_container_id'):
            raise ValueError('发送器内核配置缺失，请核对环境') from None
        try:
            saved = json.loads(safe_read(runtime._root(row) / 'runtime/agy-kernel-startup.json', private=True))
        except FileNotFoundError:
            return None
        if not isinstance(saved, dict) or set(saved) != {'account_id', 'generation', 'release', 'module_root'}:
            raise ValueError('启动内核配置需要核对')
        if saved['account_id'] != row['gateway_account_id'] or saved['generation'] != row['generation']:
            return None
        # 选中的制品属于账号环境，目标镜像的能力在重建时单独核对。
        return kernel_id(saved['module_root'])
    options = config.get('agy')
    if not isinstance(options, dict):
        raise ValueError('发送器的反重力内核配置缺失')
    return kernel_id(options.get('module_root', PLATFORM_ROOT))


def catalog(runtime, row: dict) -> dict:
    """列出已准备到此环境的候选。@param runtime 运行时。@param row 环境记录。@return 选择、代次和候选摘要。"""
    parent = runtime._root(row) / 'runtime/sender' / KERNEL_FOLDER
    current = selection(runtime, row)
    candidates = {}
    selected = None
    if parent.exists() or parent.is_symlink():
        _ordinary(parent, deployed=True, directory=True)
        for folder in sorted(parent.iterdir()):
            if IDENTIFIER.fullmatch(folder.name):
                try:
                    metadata = _receipt(folder)
                except (ValueError, OSError):
                    continue
                identity = {'backend': metadata.get('backend', 'agy'),
                    'source_version': NATIVE_SOURCES[metadata['source_sha256']][0]}
                if folder.name == current:
                    selected = identity
                if _is_active_kernel(metadata):
                    candidates[folder.name] = identity
    supported = current in candidates and supports_tool_continuation(runtime, row, current)
    hot_supported = False
    loaded_kernel = None
    sender_running: bool | None = None
    if not row.get('sender_container_id'):
        # 明确无发送器容器时才视为已停机；若存在容器但状态探测异常，保持 None（未知）绝不误报停机。
        sender_running = False
    else:
        from account_isolation import role_container
        from docker.errors import NotFound

        try:
            sender_status = runtime._sender_status(row, timeout=2)
        except NotFound:
            sender_status = None
            sender_running = False
        except Exception:
            sender_status = None
            # 若容器明确为 exited/dead 则记为停机，否则保持 None 防止探测抖动造成假成功。
            try:
                container = role_container(runtime, row, 'sender')
                container.reload()
                sender_running = False if container.status in ('exited', 'dead', 'created') else None
            except NotFound:
                sender_running = False
            except Exception:
                sender_running = None
        if isinstance(sender_status, dict):
            sender_running = True
            agy_info = sender_status.get('agy') if isinstance(sender_status.get('agy'), dict) else {}
            hot_supported = (
                sender_status.get('agy_hot_switch_protocol') == 1
                or agy_info.get('agy_hot_switch_protocol') == 1
            )
            loaded_kernel = agy_info.get('loaded_adapter_revision') or sender_status.get('loaded_adapter_revision')
    return {'generation': row['generation'], 'kernel': current, 'candidates': list(candidates),
        'candidate_implementations': candidates, 'current': kernel_identity(current, selected,
            legacy_configured=bool(row.get('sender_container_id'))),
        'tool_continuation_supported': supported,
        'hot_switch_supported': hot_supported or _hot_switch_supported(runtime, row),
        'loaded_kernel': loaded_kernel,
        'sender_running': sender_running}


def kernel_identity(identifier: str | None, candidate: dict | None, *, legacy_configured: bool = False) -> dict:
    """投影生效内核。@param identifier 实际摘要。@param candidate 配套身份。@param legacy_configured 是否仍有历史角色。@return 生效内核身份。"""
    if identifier is None and legacy_configured:
        return {'kernel': None, 'preset': None, 'source_version': RETIRED_PRESET, 'backend': 'agy'}
    preset = next((name for name, kernel in PRESET_KERNELS.items() if kernel == identifier), None)
    return {'kernel': identifier, 'preset': preset if candidate is not None else None, **(candidate or {})}


def effective_kernel(runtime, row: dict) -> dict | None:
    """只读实际环境配置与清单。@param runtime 所属运行时。@param row 账号环境。@return 生效身份或空。"""
    try:
        identifier = selection(runtime, row)
    except (KeyError, OSError, ValueError):
        return None
    candidate = None
    if identifier is not None:
        try:
            metadata = candidate_receipt(runtime._root(row), identifier)
            candidate = {'backend': metadata.get('backend', 'agy'),
                'source_version': NATIVE_SOURCES[metadata['source_sha256']][0]}
        except (OSError, ValueError):
            # 保留实际配置引用，历史或破损清单只影响版本判定。
            pass
    return kernel_identity(identifier, candidate, legacy_configured=bool(row.get('sender_container_id')))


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


def _account_image(runtime, row: dict):
    from account_isolation import role_container

    return (role_container(runtime, row, 'sender').image if row.get('sender_container_id')
            else runtime.client.images.get(runtime.image))


def _image_labels(runtime, row: dict) -> dict:
    """读取环境目标镜像能力。@param runtime 环境运行时。@param row 环境行。@return 镜像标签。"""
    image = _account_image(runtime, row)
    config = image.attrs.get('Config') if isinstance(image.attrs, dict) else None
    return (config.get('Labels') or {}) if isinstance(config, dict) else {}


def _read_registration(runtime, image) -> bytes:
    from docker.errors import NotFound

    # 只把已核对 image ID 的文件系统用于提取配套，避开发送器的可写层和挂载。
    container = runtime.client.containers.create(image.id, entrypoint=['/bin/true'], network_disabled=True)
    try:
        try:
            stream, info = container.get_archive(REGISTRATION_IMAGE_PATH)
        except NotFound:
            raise ValueError('账号环境的发行镜像缺少 1.6.1 内核配套') from None
        with closing(stream):
            if info.get('size') != REGISTRATION_BYTES or info.get('linkTarget'):
                raise ValueError('账号镜像的内核归档长度或文件类型失配')
            archive = bytearray()
            # 单文件 tar 有一个文件头、两个结束块、文件尾补齐和整条记录补齐。
            # 仅预留一个记录时，部分合法文件长度会把这两类开销跨到下一条记录。
            limit = REGISTRATION_BYTES + 4 * tarfile.BLOCKSIZE + tarfile.RECORDSIZE
            for chunk in stream:
                if len(archive) + len(chunk) > limit:
                    raise ValueError('账号镜像的内核归档长度失配')
                archive.extend(chunk)
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as outer:
            member = outer.next()
            if (member is None or member.name != REGISTRATION_ARCHIVE or not member.isfile()
                    or member.size != REGISTRATION_BYTES or outer.next() is not None):
                raise ValueError('账号镜像的内核归档条目失配')
            with outer.extractfile(member) as contents:
                raw = contents.read()
        if len(raw) != REGISTRATION_BYTES or hashlib.sha256(raw).hexdigest() != REGISTRATION_SHA256:
            raise ValueError('账号镜像的内核归档摘要失配')
        return raw
    except tarfile.TarError:
        raise ValueError('账号镜像的内核归档格式失配') from None
    finally:
        container.remove()


def prepare_preset(runtime, row: dict, preset: str) -> None:
    """从当前配置的目标账号镜像准备一个官方候选。@param runtime 所属运行时。@param row 当前环境。@param preset 产品选择。@return 无。"""
    target = PRESET_KERNELS[preset]
    version = PRESET_VERSIONS[preset]
    required_label = ACTIVE_TUI_SOURCES[version][3]
    from account_isolation import ISOLATION_VERSION
    from account_update_identity import role_release

    def check_image(image, release: str) -> None:
        labels = image.attrs['Config'].get('Labels') or {}
        if (any(labels.get(key) != value for key, value in {
                'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': release,
                'vibebench.isolation-version': str(ISOLATION_VERSION)}.items())
                or TUI_BACKEND not in (labels.get(required_label) or '').split(',')):
            raise ValueError(f'账号环境的发行镜像未声明所选 {version} 内核能力')

    if row.get('sender_container_id'):
        # 先确认运行中的发送器镜像支持所选版本的执行体与依赖，避免向不兼容旧容器热切。
        check_image(_account_image(runtime, row), role_release(runtime, row))
    # 归档摘要绑定当前控制面批次；统一从目标账号镜像提取登记包，保证旧镜像上的存量账号也能按能力热切。
    target_image = runtime.client.images.get(runtime.image)
    check_image(target_image, configured_release(runtime))
    _prepare_registered_kernel(runtime, row, target_image, target)


def _prepare_registered_kernel(runtime, row: dict, image, target: str) -> None:
    root = runtime._root(row)
    sender = root / 'runtime/sender'
    try:
        verify_candidate(root, target)
        return
    except FileNotFoundError:
        pass
    raw = _read_registration(runtime, image)
    with tempfile.TemporaryDirectory(prefix='agy-kernel-') as temporary:
        # 归档身份已核对，只提取本次使用的实际模块目录。
        prefix = target + '/agy_runtime'
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as inner:
            entries = [item for item in inner if item.name == prefix or item.name.startswith(prefix + '/')]
            if not entries or any(not (item.isdir() or item.isfile()) for item in entries):
                raise ValueError('账号镜像的内核归档内缺少所选配套')
            inner.extractall(temporary, members=entries, filter='data')
        if not root.exists():
            private_directory(root)
        os.close(directory_fd(sender, create=True))
        if stage(Path(temporary) / prefix, sender) != target:
            raise ValueError('账号镜像的内核登记身份失配')


def candidate_receipt(root: Path, identifier: str, *, verify: bool = False) -> dict:
    """读取候选身份。@param root 环境根。@param identifier 候选摘要。@param verify 是否核对实际文件。@return 候选清单。"""
    if not IDENTIFIER.fullmatch(identifier):
        raise ValueError('AGY 内核制品标识无效')
    return _receipt(root / 'runtime/sender' / KERNEL_FOLDER / identifier, verify=verify)


def verify_candidate(root: Path, identifier: str) -> None:
    """校验选中候选的实际字节。@param root 环境根。@param identifier 候选摘要。@return 无。"""
    candidate_receipt(root, identifier, verify=True)


def request_kernel(runtime, row: dict, image, identifier: str | None, *, verify: bool = False) -> tuple[str, dict]:
    """选择现役请求配套。@param runtime 所属运行时。@param row 环境。@param image 已选目标镜像。@param identifier 已保存摘要。@param verify 是否核验字节。@return 现役登记及清单。"""
    root = runtime._root(row)
    if identifier is not None:
        metadata = candidate_receipt(root, identifier, verify=verify)
        if _is_active_kernel(metadata):
            return identifier, metadata
    labels = image.attrs['Config'].get('Labels') or {}
    if TUI_BACKEND not in (labels.get(CANDIDATE_161_LABEL) or '').split(','):
        raise ValueError('目标发送器镜像缺少默认 1.6.1 V2 内核能力')
    # 旧选择可用于账本对账。只从目标镜像准备现役默认配套（1.6.1-v2）。
    _prepare_registered_kernel(runtime, row, image, DEFAULT_KERNEL)
    return DEFAULT_KERNEL, candidate_receipt(root, DEFAULT_KERNEL)


def verify_rebuild_kernel(runtime, row: dict, image_reference: str) -> None:
    """在停止旧角色前核对目标镜像与已选内核。@param runtime 所属运行时。@param row 环境记录。@param image_reference 目标镜像。@return 无。"""
    # 按移除旧发送器后的状态读选择，兼容只剩角色记录的历史重建。
    saved = selection(runtime, {**row, 'sender_container_id': None})
    image = runtime.client.images.get(image_reference)
    identifier, metadata = request_kernel(runtime, row, image, saved, verify=True)
    configured_paths({}, identifier, metadata, image.attrs['Config'].get('Labels') or {})


def _probe_running(sender, options: dict) -> None:
    """检查已登记 V2 模块和对应版本的实际执行体。@param sender 当前发送器。@param options 配套配置。@return 无。"""
    source = options.get('source_sha256')
    profile = ACTIVE_TUI_SOURCES_BY_SHA256.get(source) if isinstance(source, str) else None
    if options.get('backend') != TUI_BACKEND or profile is None:
        raise ValueError(RETIRED_KERNEL_ERROR)
    _, expected_bytes, expected_binary, _ = profile
    path = options['module_root']
    probe = ('import sys\nfrom hashlib import file_digest\nfrom pathlib import Path\n'
             'from agy_runtime import interactive, storage, tui_catalog, tui_supervisor\n'
             'from agy_runtime.adapter import installed_revision\n'
             'from PIL import Image\n'
             'from pyte import ByteStream, Screen\n'
             'installed_revision(sys.argv[2], sys.argv[3], '
             '(interactive.__file__, storage.__file__, tui_catalog.__file__, tui_supervisor.__file__))\n'
             'ByteStream(Screen(4, 2)).feed(b"ok")\n'
             'binary = Path(sys.argv[-3])\n'
             'assert binary.is_file() and binary.stat().st_size == int(sys.argv[-2])\n'
             'with binary.open("rb") as stream:\n'
             '    assert file_digest(stream, "sha256").hexdigest() == sys.argv[-1]')
    args = [path, options['adapter_revision'], TUI_BACKEND, expected_binary, str(expected_bytes), source]
    result = sender.exec_run(['timeout', '20s', 'env', 'PYTHONPATH=' + path + ':' + PLATFORM_ROOT
        + ':/usr/local/bin', 'python3', '-P', '-c', probe, *args], user='1001:1001')
    if result.exit_code:
        raise ValueError('候选包未通过目标发送器的启动检查，保留当前内核')


def recover_switch_lease(runtime, row: dict, owner: str) -> dict:
    """对账本操作的网关许可。@param runtime 中央运行时。@param row 账号归属。@param owner 原许可身份。@return 账号活动和占用快照。"""
    path = f"/admin/runtime/accounts/{row['gateway_account_id']}/lease"
    snapshot = runtime.gateway._request('GET', path)
    before = snapshot.get('lease')
    if isinstance(before, dict) and before.get('owner') == owner:
        # 不确定的节点回执先保留排他门禁。节点会按到期时间拒绝迟到的写入。
        if before['expires_at'] > time.time():
            raise KernelBusy('内核切换许可待核对')
        return runtime.gateway._request('POST', path, {'operation': 'release', 'owner': owner,
            'generation': before['generation']})
    return snapshot


def switch_lease(runtime, row: dict, owner: str, apply: Callable[[dict], dict], *, recover: bool = False) -> dict:
    """取得原账号的排他许可并提交切换。@param runtime 中央运行时。@param row 环境归属。@param owner 本操作。@param apply 受保护的写入。@param recover 是否对账持久操作。@return 实际结果。"""
    path = f"/admin/runtime/accounts/{row['gateway_account_id']}/lease"
    if recover:
        snapshot = recover_switch_lease(runtime, row, owner)
        if snapshot.get('lease') or snapshot.get('active') or snapshot.get('waiting'):
            raise KernelBusy('当前环境仍有请求或工具结果待处理')
    lease = runtime.gateway._request('POST', path, {'operation': 'prepare', 'owner': owner})
    proof = lease.get('lease')
    if not isinstance(proof, dict) or proof.get('owner') != owner or not proof.get('generation'):
        raise ValueError('当前环境维护许可未就绪')
    control = {'owner': owner, 'generation': proof['generation']}
    release = True
    try:
        if lease.get('active') or lease.get('waiting') or (not recover and runtime._running_sender_active(row)):
            raise KernelBusy('当前环境仍有请求或工具结果待处理')
        claimed = runtime.gateway._request('POST', path, {'operation': 'claim', **control}).get('lease')
        if not isinstance(claimed, dict) or claimed.get('phase') != 'claimed' or any(claimed.get(key) != value for key, value in control.items()):
            raise ValueError('当前环境维护许可未取得')
        try:
            return apply(claimed)
        except (ConnectionError, TimeoutError, RuntimeError):
            release = not recover
            raise
    finally:
        if release:
            runtime.gateway._request('POST', path, {'operation': 'release', **control})


def force_switch_lease(runtime, row: dict, owner: str, interrupt: Callable[[], None],
                       apply: Callable[[dict], dict], *,
                       before_drain: Callable[[], None] | None = None) -> dict:
    """挡住新请求并限时等待在途请求，超时后中断原发送器再提交切换。
    @param runtime 中央运行时。@param row 环境归属。@param owner 本操作。@param interrupt 中断原发送器的节点操作。
    @param apply 受保护的写入，返回 `busy` 表示原发送器仍持有工作。
    @param before_drain 在网关 `prepare` 排他许可生效后、进入排空等待前调用的可选回调（用于释放环境锁消除 ABBA 死锁）。
    @return 实际结果。
    """
    path = f"/admin/runtime/accounts/{row['gateway_account_id']}/lease"
    recover_switch_lease(runtime, row, owner)
    lease = runtime.gateway._request('POST', path, {'operation': 'prepare', 'owner': owner})
    proof = lease.get('lease')
    if not isinstance(proof, dict) or proof.get('owner') != owner or not proof.get('generation'):
        raise ValueError('当前环境维护许可未就绪')
    control = {'owner': owner, 'generation': proof['generation']}
    release = True

    def drained(limit: int) -> bool:
        nonlocal lease
        until = time.monotonic() + limit
        while lease.get('active') and time.monotonic() < until:
            time.sleep(1)
            lease = runtime.gateway._request('POST', path, {'operation': 'heartbeat', **control})
        return not lease.get('active')

    def run_interrupt():
        # 节点中断可能超过网关租约有效期，等待期间继续续租。
        runtime.gateway._request('POST', path, {'operation': 'heartbeat', **control})
        done = Event()

        def heartbeat():
            while not done.wait(10):
                try:
                    runtime.gateway._request('POST', path, {'operation': 'heartbeat', **control})
                except Exception:
                    return

        renewer = Thread(target=heartbeat, daemon=True)
        renewer.start()
        try:
            interrupt()
        finally:
            done.set()
            renewer.join(timeout=2)

    try:
        # 排他许可已落网关并挡住新请求；进入排空前先释放环境锁，让排空中的在途请求可完成 transport 准备（对齐迁移锁序）。
        if before_drain is not None:
            before_drain()
        # 排他许可期间新请求在网关排队，切换后按新内核执行，这里只等已经接纳的请求。
        interrupted = not drained(FORCE_DRAIN_SECONDS)
        if interrupted:
            run_interrupt()
            if not drained(FORCE_SETTLE_SECONDS):
                raise KernelBusy('当前环境的在途请求未能收口')
        claimed = runtime.gateway._request('POST', path, {'operation': 'claim', **control}).get('lease')
        if not isinstance(claimed, dict) or claimed.get('phase') != 'claimed' or any(claimed.get(key) != value for key, value in control.items()):
            raise ValueError('当前环境维护许可未取得')
        try:
            result = apply(claimed)
            if result.get('busy') and not interrupted:
                # 网关已无在途请求，原发送器仍持有工具等待。仍在排他许可内中断，续期后再提交一次。
                run_interrupt()
                claimed = runtime.gateway._request('POST', path, {'operation': 'heartbeat', **control}).get('lease')
                result = apply(claimed)
            return result
        except (ConnectionError, TimeoutError, RuntimeError):
            # 节点回执不明时保留排他许可，到期前不让迟到的写入与新请求交错。
            release = False
            raise
    finally:
        if release:
            runtime.gateway._request('POST', path, {'operation': 'release', **control})


def activate(runtime, row: dict, change: dict, running_sender, *, lease: dict | None = None,
             startup: bool = False, hot: bool = False) -> dict:
    """在环境锁内切换请求内核：支持免重启双监督器热切（hot=True）及既有网关排他租约切换。
    @param runtime 运行时。@param row 最新环境记录。@param change 冻结选择。
    @param running_sender 当前发送器或空。@param lease 中央已认领许可。
    @param startup 允许在首次创建前保存。@param hot 是否走双监督器免重启热切协议。
    @return 更新后的选择目录。
    """
    if (set(change) != {'expected_generation', 'expected_kernel', 'kernel'}
            or type(change['expected_generation']) is not int or change['expected_generation'] != row['generation']):
        raise ValueError('环境代次已变化，请刷新后重试')
    current = selection(runtime, row)
    if change['expected_kernel'] != current:
        raise ValueError('内核已变化，请刷新后重试')
    target = change['kernel']
    if target is None:
        raise ValueError(RETIRED_KERNEL_ERROR)
    if type(target) is not str or not IDENTIFIER.fullmatch(target):
        raise ValueError('候选内核摘要无效')
    try:
        metadata = candidate_receipt(runtime._root(row), target, verify=True)
    except (ValueError, OSError):
        raise ValueError('当前环境的候选内核不存在或校验失败') from None
    if not _is_active_kernel(metadata):
        raise ValueError(RETIRED_KERNEL_ERROR)
    if target == current:
        return catalog(runtime, row)
    labels = _image_labels(runtime, row)

    if hot:
        if running_sender is None:
            raise _HotSwitchFallback()
        from account_runtime import RuntimeBusy

        try:
            status = runtime._sender_status(row, timeout=5)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise _HotSwitchFallback() from error
        agy_status = status.get('agy') if isinstance(status, dict) else None
        if not isinstance(agy_status, dict) or agy_status.get('agy_hot_switch_protocol') != 1:
            raise _HotSwitchFallback()
        draining_count = int(agy_status.get('draining_controllers') or 0)
        max_draining = int(agy_status.get('max_draining_controllers') or 2)
        draining_revs = agy_status.get('draining_revisions') or []
        active_total = int(agy_status.get('active') or 0)
        draining_active = int(agy_status.get('draining_active') or 0)
        if (draining_count >= max_draining
                and target not in draining_revs
                and active_total > draining_active):
            raise KernelBusy('AGY 排空监督器已达上限，请等待旧代次收口')
        try:
            original_config = runtime.read_sender_configuration(row)
        except FileNotFoundError as error:
            raise _HotSwitchFallback() from error
        binding = original_config['binding']
        original_agy = original_config.get('agy') or {}
        if (binding['environment_id'] != row['environment_id']
                or binding['account_id'] != row['gateway_account_id']
                or binding['generation'] != row['generation']
                or kernel_id(original_agy.get('module_root', PLATFORM_ROOT)) != current):
            raise ValueError('发送器归属或当前内核已变化，请刷新')
        options = configured_paths({}, target, metadata, labels)
        if (original_agy.get('backend') != TUI_BACKEND
                or original_agy.get('work_root') == options['work_root']):
            raise _HotSwitchFallback()
        _probe_running(running_sender, options)
        next_config = {
            **original_config,
            'agy': configured_paths(original_agy, target, metadata, labels),
        }
        runtime._write_sender_config(row, next_config)
        try:
            receipt = runtime._sender_agy_reload(row, target, timeout=20)
            if receipt.get('loaded_adapter_revision') != target:
                raise ValueError('AGY 内核热加载后的生效修订与目标不符')
        except Exception as error:
            # 目标监督器握手失败：按原配置 CAS 写回并核验原活跃控制器恢复；回滚任一步失败严禁静默吞错。
            rollback_errors: list[str] = []
            try:
                latest = runtime.read_sender_configuration(row)
                if (latest.get('binding', {}).get('environment_id') == row['environment_id']
                        and latest.get('binding', {}).get('generation') == row['generation']
                        and isinstance(latest.get('agy'), dict)
                        and latest['agy'].get('module_root') == next_config['agy']['module_root']):
                    runtime._write_sender_config(row, original_config)
            except Exception as rollback_err:
                rollback_errors.append(f'原配置写回失败({type(rollback_err).__name__})')
            if not rollback_errors and current is not None and agy_status.get('loaded_adapter_revision') == current:
                try:
                    restored = runtime._sender_agy_reload(row, current, timeout=10)
                    if restored.get('loaded_adapter_revision') != current:
                        rollback_errors.append('原控制器回滚后生效修订不符')
                except Exception as reload_err:
                    rollback_errors.append(f'原控制器恢复失败({type(reload_err).__name__})')
            if rollback_errors:
                raise RuntimeError('AGY 内核热切失败且回滚未确认：' + '；'.join(rollback_errors)) from error
            if isinstance(error, RuntimeBusy):
                raise KernelBusy(str(error)) from error
            raise
        return catalog(runtime, row)

    def apply(proof: dict) -> dict:
        if lease is not None and runtime._running_sender_active(row):
            raise KernelBusy('当前环境仍有请求或工具结果待处理')
        options = configured_paths({}, target, metadata, labels)
        if running_sender is not None:
            _probe_running(running_sender, options)
            if lease is None:
                path = f"/admin/runtime/accounts/{row['gateway_account_id']}/lease"
                runtime.gateway._request('POST', path, {'operation': 'heartbeat',
                    'owner': proof['owner'], 'generation': proof['generation']})
        if lease is not None and (proof.get('phase') != 'claimed' or proof.get('exclusive') is not True
                or type(proof.get('expires_at')) is not int or proof['expires_at'] <= time.time()):
            raise KernelBusy('当前环境维护许可已变化')
        try:
            config = runtime.read_sender_configuration(row)
        except FileNotFoundError:
            if not startup or row.get('sender_container_id'):
                raise
            atomic_json(runtime._root(row) / 'runtime/agy-kernel-startup.json', {
                'account_id': row['gateway_account_id'], 'generation': row['generation'],
                'release': configured_release(runtime), 'module_root': options['module_root'],
            })
        else:
            binding = config['binding']
            if (binding['environment_id'] != row['environment_id'] or binding['account_id'] != row['gateway_account_id']
                    or binding['generation'] != row['generation'] or kernel_id(config['agy']['module_root']) != current):
                raise ValueError('发送器归属或当前内核已变化，请刷新')
            config['agy'] = configured_paths(config['agy'], target, metadata, labels)
            runtime._write_sender_config(row, config)
        return catalog(runtime, row)

    if lease is not None:
        return apply(lease)
    return switch_lease(runtime, row, 'maintenance:' + uuid.uuid4().hex, apply)


def select_kernel(runtime, row: dict, dispatch: Callable, change: dict) -> dict:
    """优先沿双监督器协议免租约热切换；旧发送器或冷环境回退由中央取得网关排他许可切换。
    @param runtime 中央运行时。@param row 最新环境记录。@param dispatch 节点控制分派。@param change 冻结选择。
    @return 更新后的内核目录。
    """
    if (set(change) != {'expected_generation', 'expected_kernel', 'kernel'}
            or type(change['expected_generation']) is not int or change['expected_generation'] != row['generation']):
        raise ValueError('环境代次已变化，请刷新后重试')
    target = change['kernel']
    if target is None:
        raise ValueError(RETIRED_KERNEL_ERROR)
    if type(target) is not str or not IDENTIFIER.fullmatch(target):
        raise ValueError('候选内核摘要无效')
    # 混合版本期间旧远端节点仍可能接受 V1 精确摘要；中央在持租和派发前核对节点目录中的目标身份。
    observed = dispatch(row, 'kernel-read', {})
    implementations = observed.get('candidate_implementations') if isinstance(observed, dict) else None
    if not isinstance(implementations, dict):
        raise ValueError('所属节点未声明现役 V2 候选身份，请先升级节点')
    if target in implementations and not _is_active_implementation(implementations[target]):
        raise ValueError(RETIRED_KERNEL_ERROR)
    current_info = observed.get('current') if isinstance(observed, dict) else None
    if (target not in implementations and isinstance(current_info, dict)
            and current_info.get('kernel') == target and not _is_active_implementation(current_info)):
        raise ValueError(RETIRED_KERNEL_ERROR)

    result = None
    if isinstance(observed, dict) and observed.get('hot_switch_supported') is True:
        hot_result = dispatch(row, 'kernel-apply', {'change': change, 'startup': False, 'hot': True})
        if not hot_result.get('fallback_legacy'):
            result = hot_result

    if result is None:
        def apply(lease: dict) -> dict:
            return dispatch(row, 'kernel-apply', {'change': change, 'lease': lease, 'startup': False})

        # 中央统一持租，远端节点不直连网关；回执丢失时保留排他许可至自然到期，避免迟到写入与新请求交错。
        result = switch_lease(runtime, row, 'maintenance:' + uuid.uuid4().hex, apply, recover=True)

    if result.get('busy'):
        raise KernelBusy('当前环境仍有请求或工具结果待处理')
    if result.get('error'):
        raise ValueError(result['error'])
    if not isinstance(result.get('catalog'), dict):
        raise ValueError('反重力内核切换回执无效')
    return filter_active_catalog(result['catalog'])


def kernel_control(runtime, row: dict, action: str, body: dict) -> dict:
    """在真实执行节点核对并处理内核管理。@param runtime 所属运行时。@param row 环境归属。@param action 内核动作。@param body 私有操作参数。@return 实际目录或操作回执。"""
    from docker.errors import DockerException

    from account_isolation import role_container

    if action == 'kernel-read':
        return catalog(runtime, row)
    if action == 'kernel-interrupt':
        sender = role_container(runtime, row, 'sender') if row.get('sender_container_id') else None
        if sender is not None:
            sender.reload()
            if sender.status == 'running':
                # 只在中央持有网关排他许可时调用，新请求已在网关排队，重启只中断已接纳的请求。
                sender.restart(timeout=10)
                # 随后的切换要读取新发送器的活动，等它能回报后再交还。
                until = time.monotonic() + 30
                while True:
                    try:
                        runtime._sender_active(row)
                        break
                    except OSError:
                        if time.monotonic() >= until:
                            raise
                        time.sleep(.2)
        return {}
    if action == 'kernel-set':
        sender = role_container(runtime, row, 'sender') if row.get('sender_container_id') else None
        if sender is not None:
            sender.reload()
        return activate(runtime, row, body, sender if sender is not None and sender.status == 'running' else None)
    try:
        if action == 'kernel-stage':
            preset = body.get('preset')
            if not isinstance(preset, str) or preset not in PRESET_KERNELS:
                raise ValueError('反重力请求内核选项无效')
            prepare_preset(runtime, row, preset)
            return {}
        if action != 'kernel-apply':
            raise ValueError('反重力内核操作凭证无效')
        hot = body.get('hot') is True
        if not hot and not isinstance(body.get('lease'), dict):
            raise ValueError('反重力内核操作凭证无效')
        sender = role_container(runtime, row, 'sender') if row.get('sender_container_id') else None
        if sender is not None:
            sender.reload()
        running = sender if sender is not None and sender.status == 'running' else None
        result = activate(
            runtime,
            row,
            body['change'],
            running,
            lease=None if hot else body['lease'],
            startup=bool(body.get('startup', False)),
            hot=hot,
        )
        return {'catalog': result}
    except _HotSwitchFallback:
        return {'fallback_legacy': True}
    except KernelBusy:
        return {'busy': True}
    except ValueError as error:
        return {'error': str(error)}
    except (DockerException, OSError):
        return {'error': '账号环境的内核配套或发送器暂不可用，请核对后重试'}
