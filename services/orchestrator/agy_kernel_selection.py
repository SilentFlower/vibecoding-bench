"""在中央记录反重力产品改选，按当前环境归属收口。"""

import json
import re
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

from docker.errors import DockerException
from requests.exceptions import RequestException

from account_update_identity import configured_release
from agy_auth import KNOWN_TUI_SOURCES
from agy_environment import lookup_environment
from agy_kernel import IDENTIFIER, KernelBusy, force_switch_lease, recover_switch_lease, switch_lease
from agy_kernel_release import PRESET_KERNELS, RETIRED_KERNEL_ERROR, RETIRED_PRESETS
from runtime_files import atomic_json, private_directory
from system_update_contract import safe_read

ENVIRONMENT_ID = re.compile(r'[0-9a-f]{32}')


def _folder(runtime) -> Path:
    return runtime.data / 'agy-kernel-selections'


def _path(runtime, row: dict) -> Path:
    return _folder(runtime) / (row['environment_id'] + '.json')


def _source_path(runtime, row: dict) -> Path:
    return runtime.data / 'agy-kernel-sources' / (row['environment_id'] + '.json')


def record_observed_source_version(runtime, row: dict, source_version: str | None) -> None:
    """在中央记录远端或已观测 AGY 环境的原生内核版本，供管理侧查用量/查模型/续期跟随切换。
    @param runtime 中央运行时。
    @param row 账号环境记录。
    @param source_version 已核验的原生版本（如 1.5.20 / 1.6.1）。
    @return 无。
    """
    if source_version not in KNOWN_TUI_SOURCES:
        return
    environment_id = row.get('environment_id')
    account_id = row.get('gateway_account_id')
    if (not isinstance(environment_id, str) or not ENVIRONMENT_ID.fullmatch(environment_id)
            or type(account_id) is not int or account_id < 1):
        return
    path = _source_path(runtime, row)
    private_directory(path.parent)
    atomic_json(path, {'account_id': account_id, 'environment_id': environment_id, 'source_version': source_version})


def observed_source_version(runtime, row: dict) -> str | None:
    """读取中央已记录的 AGY 环境原生内核版本。
    @param runtime 中央运行时。
    @param row 账号环境记录。
    @return 已校验的原生版本，缺失或归属不符时返回 None。
    """
    environment_id = row.get('environment_id')
    account_id = row.get('gateway_account_id')
    if (not isinstance(environment_id, str) or not ENVIRONMENT_ID.fullmatch(environment_id)
            or type(account_id) is not int or account_id < 1):
        return None
    try:
        record = json.loads(safe_read(_source_path(runtime, row), private=True))
    except (FileNotFoundError, OSError, ValueError):
        return None
    if (not isinstance(record, dict) or set(record) != {'account_id', 'environment_id', 'source_version'}
            or record['account_id'] != account_id or record['environment_id'] != environment_id
            or record['source_version'] not in KNOWN_TUI_SOURCES):
        return None
    return record['source_version']


def _read(runtime, row: dict) -> dict | None:
    try:
        record = json.loads(safe_read(_path(runtime, row), private=True))
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or set(record) != {'account_id', 'generation', 'assignment_revision',
            'release', 'expected_kernel', 'preset', 'revision', 'error'}
            or type(record['account_id']) is not int or record['account_id'] != row['gateway_account_id']
            or type(record['generation']) is not int or record['generation'] < 0
            or type(record['assignment_revision']) is not int or record['assignment_revision'] < 0
            or not isinstance(record['release'], str)
            or (record['expected_kernel'] is not None and (not isinstance(record['expected_kernel'], str)
                or not IDENTIFIER.fullmatch(record['expected_kernel'])))
            or not isinstance(record['preset'], str)
            or record['preset'] not in RETIRED_PRESETS and record['preset'] not in PRESET_KERNELS
            or not isinstance(record['revision'], str) or not ENVIRONMENT_ID.fullmatch(record['revision'])
            or record['error'] is not None and not isinstance(record['error'], str)):
        raise ValueError('内核切换记录需要核对')
    return record


def _owner(record: dict) -> str:
    return 'maintenance:agy-kernel:' + record['revision']


def state(runtime, row: dict, current: dict | None) -> dict:
    """组合已应用内核与中央待切。@param runtime 中央运行时。@param row 账号环境。@param current 节点返回的生效身份。@return 公开状态。"""
    try:
        record = _read(runtime, row)
    except (ValueError, OSError):
        return {'current': current, 'pending': None, 'revision': None, 'error': '内核切换记录需要核对'}
    if record and record['preset'] in RETIRED_PRESETS:
        return {'current': current, 'pending': None, 'revision': record['revision'], 'error': RETIRED_KERNEL_ERROR}
    pending = record['preset'] if record and record['error'] is None else None
    return {'current': current, 'revision': record['revision'] if record else None,
        'pending': pending if pending != (current or {}).get('preset') else None,
        'error': record['error'] if record else None}


def _assignment(row: dict, placement) -> int:
    if placement is None:
        return 0
    assignment = placement.store.agy_assignment(row['gateway_account_id'])
    if assignment['phase'] != 'ready':
        raise KernelBusy('反重力账号节点归属正在调整')
    return assignment['revision']


def _is_stale(runtime, row: dict, placement, record: dict) -> bool:
    """检查待切记录相对当前环境代次、发布版本与节点归属是否已过期。
    @param runtime 中央运行时。@param row 最新环境行。@param placement 归属路由。@param record 待切记录。
    @return 环境代次/归属/发布版本变化或正在退役/删除时返回 True。
    """
    return (record['generation'] != row['generation']
            or record['release'] != configured_release(runtime)
            or record['assignment_revision'] != _assignment(row, placement)
            or row['state'] == 'retired'
            or 'agy_account_deletion' in json.loads(row['fingerprint_json']))


def _kernel_confirmed(observed: dict, target: str, *, require_loaded: bool = False) -> bool:
    """所有收口分支共用的实际加载证明：禁止仅凭残留 `sender.json` 或状态探测失败误判热切成功。

    :param observed: `kernel-read` 返回的观测快照。
    :param target: 目标内核摘要。
    :param require_loaded: 是否强制要求发送器明确加载目标内核（热切路径为 True）。
    :return: 确认目标内核真实生效时返回 True。
    """
    if observed.get('kernel') != target:
        return False
    if observed.get('sender_running') is False:
        return True
    loaded = observed.get('loaded_kernel')
    if loaded is not None:
        return loaded == target
    if require_loaded or observed.get('hot_switch_supported') is True or observed.get('sender_running') is None:
        # 未知发送器状态（探测失败 -> sender_running=None）或支持热切却无 loaded_kernel 时一律 fail-closed。
        return False
    return True


def _advance(runtime, row: dict, placement, dispatch: Callable, record: dict, observed: dict, *,
             force: bool = False, release_before_drain: Callable[[], None] | None = None) -> dict:
    path = _path(runtime, row)
    owner = _owner(record)
    target = PRESET_KERNELS[record['preset']]
    environment_id = row['environment_id']
    lock_released = False

    def release_for_drain() -> None:
        nonlocal lock_released
        if release_before_drain is not None and not lock_released:
            lock_released = True
            release_before_drain()

    def reacquire():
        # 仅当此前已为排空释放环境锁时才重新加锁，同时兼容 RLock 与不可重入锁测试夹具。
        return runtime.environment_lock(environment_id) if lock_released else nullcontext()

    def verify_locked_record() -> dict:
        """在重获的环境锁内复核当前环境行与待切记录 revision 未被并发改写。@return 校验通过的最新环境行。"""
        fresh_row = lookup_environment(runtime, environment_id)
        if fresh_row is None:
            raise KernelBusy('账号环境已变化')
        fresh_record = _read(runtime, fresh_row)
        if fresh_record is None or fresh_record['revision'] != record['revision'] or fresh_record['error'] is not None:
            raise KernelBusy('内核切换记录已被更新')
        if _is_stale(runtime, fresh_row, placement, fresh_record):
            raise ValueError('账号环境或生效内核已变化，请刷新后重试')
        return fresh_row

    try:
        current = observed['kernel']
        stale = _is_stale(runtime, row, placement, record)
        if stale or current == target or current != record['expected_kernel']:
            recover_switch_lease(runtime, row, owner)
            if stale or current != target:
                raise ValueError('账号环境或生效内核已变化，请刷新后重试')
            # 即使 sender.json 已为 target，仍必须通过 _kernel_confirmed 核验发送器真实 loaded_kernel，
            # 防止上轮热切回滚写盘失败留下的残留 sender.json 在下轮后台重入时误删待切记录。
            if not _kernel_confirmed(observed, target):
                raise RuntimeError('发送器实际加载内核尚未与配置一致，保留待切记录待核对')
            path.unlink(missing_ok=True)
            return observed
        staged = dispatch(row, 'kernel-stage', {'preset': record['preset']})
        if staged.get('error'):
            raise ValueError(staged['error'])
        change = {'expected_generation': row['generation'], 'expected_kernel': current, 'kernel': target}

        result = None
        used_hot_switch = False
        if observed.get('hot_switch_supported') is True:
            hot_result = dispatch(row, 'kernel-apply', {'change': change, 'startup': True, 'hot': True})
            if not hot_result.get('fallback_legacy'):
                result = hot_result
                used_hot_switch = True

        if result is None:
            def apply(lease):
                with reacquire():
                    fresh_row = verify_locked_record() if lock_released else row
                    return dispatch(fresh_row, 'kernel-apply', {'change': change, 'lease': lease, 'startup': True})

            def interrupt():
                with reacquire():
                    fresh_row = verify_locked_record() if lock_released else row
                    try:
                        dispatch(fresh_row, 'kernel-interrupt', {})
                    except (ValueError, OSError, DockerException, RequestException) as error:
                        # 旧节点不认识中断操作时保留待切，等原请求自然收口。
                        raise KernelBusy('所属节点暂不能中断原发送器') from error

            if force:
                result = force_switch_lease(
                    runtime,
                    row,
                    owner,
                    interrupt,
                    apply,
                    before_drain=release_for_drain if release_before_drain is not None else None,
                )
            else:
                result = switch_lease(runtime, row, owner, apply, recover=True)
        # 必须等待 force_switch_lease 在 finally 成功释放网关排他租约后，再重获环境锁删除待切记录，
        # 避免释放失败或重启时丢失原 owner 恢复入口造成永久门禁。
        with reacquire():
            if lock_released:
                fresh_row = lookup_environment(runtime, environment_id)
                fresh_record = _read(runtime, fresh_row) if fresh_row is not None else None
                if fresh_row is None or fresh_record is None or fresh_record['revision'] != record['revision']:
                    return observed
            else:
                fresh_row = row
            if result.get('busy'):
                return observed
            if result.get('error'):
                # 写入后回执或目录读取也可能失败，重新读取实际生效值并共用 _kernel_confirmed 核验。
                observed = dispatch(fresh_row, 'kernel-read', {})
                if not _kernel_confirmed(observed, target, require_loaded=used_hot_switch):
                    raise ValueError(result['error'])
            else:
                observed = result['catalog']
            path.unlink(missing_ok=True)
    except (KernelBusy, ConnectionError, TimeoutError, RuntimeError, RequestException):
        # 阻塞或节点回执不明时留给后台按原操作和实际配置继续核对。
        pass
    except (ValueError, OSError, DockerException) as error:
        detail = str(error) if isinstance(error, ValueError) else '请求内核准备失败，请核对账号环境后重试'
        with reacquire():
            if lock_released:
                fresh_row = lookup_environment(runtime, environment_id)
                fresh_record = _read(runtime, fresh_row) if fresh_row is not None else None
                if fresh_record is None or fresh_record['revision'] != record['revision']:
                    return observed
            atomic_json(path, {**record, 'error': detail})
    return observed


def request(runtime, row: dict, placement, dispatch: Callable, change: dict) -> dict:
    """按展示的环境及待切版本保存显式选择。@param runtime 中央运行时。@param row 当前账号环境。@param placement 归属路由。@param dispatch 节点控制。@param change 已校验请求。@return 实际目录与改选状态。"""
    if change['expected_account_id'] != row['gateway_account_id']:
        raise ValueError('反重力账号与环境归属不一致')
    observed = dispatch(row, 'kernel-read', {})
    record = _read(runtime, row)
    if (change['expected_generation'] != row['generation'] or change['expected_kernel'] != observed['kernel']
            or change['expected_revision'] != (record['revision'] if record else None)):
        raise ValueError('环境内核状态已变化，请刷新后重试')
    revision = _assignment(row, placement)
    if row['state'] == 'retired' or 'agy_account_deletion' in json.loads(row['fingerprint_json']):
        raise ValueError('反重力账号环境正在退役')
    if record:
        recover_switch_lease(runtime, row, _owner(record))
    record = {'account_id': row['gateway_account_id'], 'generation': row['generation'],
        'assignment_revision': revision, 'release': configured_release(runtime), 'expected_kernel': observed['kernel'],
        'preset': change['preset'], 'revision': uuid.uuid4().hex, 'error': None}
    atomic_json(_path(runtime, row), record)
    observed = _advance(runtime, row, placement, dispatch, record, observed)
    return {**observed, 'selection': state(runtime, row, observed['current'])}


def reconcile(runtime, placement, dispatch: Callable) -> None:
    """推进已经保存的待切，账号之间独立恢复。@param runtime 中央运行时。@param placement 归属路由。@param dispatch 节点控制。@return 无。"""
    for path in _folder(runtime).glob('*.json'):
        environment = path.stem
        if not ENVIRONMENT_ID.fullmatch(environment):
            continue
        lock = runtime.environment_lock(environment)
        if not lock.acquire(blocking=False):
            continue
        lock_held = True

        def release_lock() -> None:
            nonlocal lock_held
            if lock_held:
                lock_held = False
                lock.release()

        try:
            row = lookup_environment(runtime, environment)
            if row is None:
                continue
            record = _read(runtime, row)
            if record is not None and record['error'] is None:
                # 所属节点离线时也能对账原租约，避免网络恢复后旧许可继续阻塞账号。
                recover_switch_lease(runtime, row, _owner(record))
                if record['preset'] in RETIRED_PRESETS:
                    atomic_json(path, {**record, 'error': RETIRED_KERNEL_ERROR})
                else:
                    # 改选时已试过空闲切换。后台按平台换版的方式强制收口，且在网关 prepare 生效后释放环境锁再排空。
                    _advance(
                        runtime,
                        row,
                        placement,
                        dispatch,
                        record,
                        dispatch(row, 'kernel-read', {}),
                        force=True,
                        release_before_drain=release_lock,
                    )
        except (ValueError, RuntimeError, OSError, DockerException, RequestException):
            # 单个环境离线或正在维护时保留记录，下一轮按实际归属重读。
            continue
        finally:
            release_lock()
