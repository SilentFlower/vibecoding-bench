#!/usr/bin/env python3
"""独立平台更新执行器：持久操作、签名发现、单例切换与故障恢复。"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import select
import socket
import socketserver
import struct
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from source_layout import source_path
from socket import SOL_SOCKET, SO_PEERCRED
from urllib.parse import parse_qs, quote, urlsplit

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(source_path(REPO, 'orchestrator')))
from runtime_files import atomic_json, atomic_text, directory_fd
from runtime_names import account_rebuild_required
from storage_maintenance import acquire_storage_lock
from system_update_contract import (DEPLOYMENT_RE, DOWNLOAD_ROOT, INDEX_LIMIT, MANIFEST_LIMIT,
    RELEASE_RE, REPOSITORY, ROLES, SHA_RE, TERMINAL, compatible_data, compatible_scratchpad, fetch_bytes, fetch_repository_file, safe_read, strict_json,
    utc_now, validate_index, validate_operation, validate_release, verify_signed, validate_migration_plan, validate_migration_evidence)
from system_update_host import ControlHealthTimeout, HostDeployment, MigrationCleanupError
from system_update_image_records import (CONFIG_SHA, IMAGE_RETAINED_RETRY_SECONDS, IMAGE_RETENTION_PATH,
    IMAGE_WRITE_RETRY_SECONDS, NODE_KEY, PAGE_SIZE, canonical_uuid, image_record, image_retention_lock,
    image_write_grace, protection_keys)
from system_update_bluegreen import (DEFAULT_BLUE_DRAIN_HOLD_MS, DEFAULT_INGRESS_HOLD_MS,
    FallbackToOfflinePath, opposite_slot, wait_source_orchestrator_quiesced)
from system_update_gate import CONTROL_HEALTH_TIMEOUT_SECONDS, read_ingress_upstream
from system_update_rollout import REMOTE_NODE_COMPLETED_PATH

DONE = TERMINAL | {'prepared'}
STATE_LIMIT = 8 * 1024 * 1024
# 正常安装约 10 步；恢复反复进入阶段时只保留最近记录，避免操作文件无界增长。
STEP_LIMIT = 64
FAST_CUTOVER_SETTLE_SECONDS = 30
ACCOUNT_ROLLOUT_RETRY_SECONDS = 15
IMAGE_IDLE_RECHECK_SECONDS = 300
IMAGE_PAGE_CONTINUE_SECONDS = 15
EVENT_LIMIT = 200
MAX_SSE_SUBSCRIBERS = 8
SSE_KEEPALIVE_SECONDS = 15.0
PREFETCH_JOIN_TIMEOUT_SECONDS = 25
BLUE_ORCH_QUIESCE_HOLD_MS = 15000
BLUE_ORCH_QUIESCE_TIMEOUT_SECONDS = 10.0
# 切前静止刷新后的 15s 原编排短租期内，须在 13.0s 内完成候选槽 activate-serving、健康验收与滚动登记，
# 确保进入 /_ingress/hold 前原编排绝无一毫秒退出排空态重新放开后台巡检。
BLUE_ORCH_PRE_HOLD_VERIFY_BUDGET_SECONDS = 13.0
# hold 阶段短租期为 4.0s（严格短于 5.0s 入口 hold）；仅保留极轻的排空收紧/提交/切流在 hold 窗内，
# 为原子提交、/_ingress/switch 与升级持久排空预留至少 0.8s 安全余量，杜绝旧编排租期失效后仍跨提交点。
BLUE_CUTOVER_PRE_COMMIT_BUDGET_SECONDS = 3.2
_LOG = logging.getLogger(__name__)

_PHASE_EVENTS = {
    'preparing': ('info', '开始下载并校验目标镜像'),
    'prepared': ('success', '目标镜像已就绪，可随时重启切换'),
    'draining': ('info', '暂停新接单并等待在途工作收口'),
    'snapshotting': ('info', '正在保存平台与网关双库快照'),
    'migrating': ('info', '正在执行数据库迁移'),
    'switching': ('info', '正在切换平台与网关服务'),
    'verifying': ('info', '正在验证新版本控制服务健康'),
    'committing': ('info', '新版本验证通过，正在提交安装结果'),
    'cleaning': ('info', '正在后台回收旧镜像与历史快照'),
    'succeeded': ('success', '系统更新完成，平台已恢复接单'),
    'succeeded_cleanup_pending': ('warning', '新版本已生效，旧制品回收待重试'),
    'restoring_data': ('warning', '正在恢复双库快照'),
    'restoring': ('warning', '切换未通过验证，正在恢复原版本'),
    'restored': ('warning', '已恢复至原版本并重新开放接单'),
    'failed': ('error', '本次系统更新未完成'),
    'cancelled': ('info', '本次系统更新已取消'),
    'reconcile': ('error', '维护状态需要对账，请核对更新详情'),
}


def _format_transfer_size(value: int) -> str:
    """将字节数格式化为可读的二进制容量。@param value 字节数。@return 可读容量文本。"""
    units = ('B', 'KiB', 'MiB', 'GiB')
    amount = float(value)
    index = 0
    while amount >= 1024 and index < len(units) - 1:
        amount /= 1024
        index += 1
    return f'{amount:.1f} {units[index]}' if index else f'{int(amount)} B'


class UpdateConflict(ValueError):
    """冻结的现场或操作身份发生变化，对外返回 409。"""


def validate_policy(value: dict) -> dict:
    """核对首次接入固化的单一部署策略。

    :param value: root 私有策略。
    :return: 原策略。
    """
    fields = {'schema_version', 'deployment', 'data_root', 'env_file', 'state_root', 'public_key',
        'compose_file', 'compose_file_sha256', 'override_file', 'override_file_sha256'}
    if set(value) != fields or type(value['schema_version']) is not int or value['schema_version'] not in (1, 2):
        raise ValueError('更新服务策略格式无效')
    if not isinstance(value['deployment'], str) or not DEPLOYMENT_RE.fullmatch(value['deployment']):
        raise ValueError('更新服务部署身份无效')
    for key in ('public_key', 'compose_file_sha256', 'override_file_sha256'):
        if not isinstance(value[key], str) or not SHA_RE.fullmatch(value[key]):
            raise ValueError('更新服务策略摘要无效')
    for key in ('data_root', 'env_file', 'state_root', 'compose_file', 'override_file'):
        path = Path(value[key])
        if not path.is_absolute() or path != path.resolve() or '..' in path.parts:
            raise ValueError('更新服务策略路径必须为固化真实绝对路径')
    if Path(value['state_root']).is_relative_to(Path(value['data_root'])):
        raise ValueError('更新状态根需要独立于业务数据根')
    return value


class SystemUpdater:
    """负责一个部署的独占更新，操作日志先于副作用落盘。"""

    def __init__(self, policy: dict, backend=None) -> None:
        """读取已有安装状态，未知状态保持维护恢复路径。

        :param policy: 已校验固定策略。
        :param backend: 测试可注入受控宿主边界。
        :return: None。
        """
        self.policy = validate_policy(policy)
        self.root = Path(policy['state_root'])
        self.bench = Path(policy['data_root']) / 'bench'
        self.backend = backend or HostDeployment(policy)
        self.lock = threading.RLock()
        self.idle_image_cleanup = threading.Lock()
        self.image_cleanup_cursor = ''
        self.image_retry_after: dict[str, float] = {}
        self.worker = None
        self.prefetch_worker = None
        self.cleanup_worker = None
        self.rollout_worker = None
        self.rollout_retry = None
        self.blue_drain_worker = None
        self.blue_drain_stop = threading.Event()
        self.draining_active_accounts: set[int] = set()
        self.activating_tui_kernel = False
        self.checking = False
        self._verified = {}
        self._event_lock = threading.Lock()
        self._event_cond = threading.Condition(self._event_lock)
        self._events: deque[dict] = deque(maxlen=EVENT_LIMIT)
        self._event_seq = 0
        self._event_stream_id = str(uuid.uuid4())
        self._sse_subscribers = 0
        self.state = strict_json(safe_read(self.root / 'state.json', STATE_LIMIT, private=True), STATE_LIMIT)
        if (self.state.get('schema_version') != 1 or self.state.get('deployment') != policy['deployment']
                or not isinstance(self.state.get('revision'), str) or not isinstance(self.state.get('history'), list)):
            raise ValueError('系统更新安装状态损坏，需要恢复')
        validate_release(self.state['current']['release'])
        # 当前安装和回退来源均必须能由首次接入的信任根重新复核。
        for installation in [self.state['current'], *self.state['history']]:
            signed = self.load_release(installation['release']['release'])
            if installation['release'] != signed or set(installation['selection']) != {'control', 'account'}:
                raise ValueError('安装记录与受信发行来源不符')
            for role, selected in installation['selection'].items():
                source = self.load_release('system-' + selected['release'])
                if selected != source[role]:
                    raise ValueError('已选组件与其签名来源不符')
            if installation['selection']['control'] != signed['control']:
                raise ValueError('控制服务来源与安装发行不符')

    def emit_event(self, step: str, level: str, message: str, *, operation_id: str | None = None,
                   progress_percent: int | None = None) -> dict:
        """向内存环形缓冲写入一条脱敏实时进度事件并唤醒 SSE 订阅方。

        :param step: 简短阶段标识（如 prepare / download / node / switch）。
        :param level: 级别（info / success / warning / error）。
        :param message: 脱敏中文说明。
        :param operation_id: 可选关联操作 UUID。
        :param progress_percent: 可选 0~100 进度百分比。
        :return: 已分配序号的事件字典。
        """
        with self._event_cond:
            self._event_seq += 1
            entry: dict = {'id': self._event_seq, 'ts': utc_now(), 'operation_id': operation_id,
                'step': str(step)[:32], 'level': level if level in ('info', 'success', 'warning', 'error') else 'info',
                'message': str(message)[:240]}
            if isinstance(progress_percent, int) and 0 <= progress_percent <= 100:
                entry['progress_percent'] = progress_percent
            self._events.append(entry)
            self._event_cond.notify_all()
            return entry

    def acquire_sse_slot(self) -> bool:
        """为 SSE 订阅申请有界并发名额，防止连接泛滥耗尽线程与 FD。@return 是否申请成功。"""
        with self._event_lock:
            if self._sse_subscribers >= MAX_SSE_SUBSCRIBERS:
                return False
            self._sse_subscribers += 1
            return True

    def release_sse_slot(self) -> None:
        """归还 SSE 订阅并发名额。@return None。"""
        with self._event_lock:
            self._sse_subscribers = max(0, self._sse_subscribers - 1)

    def normalize_event_cursor(self, after_id: int) -> int:
        """若客户端携带旧进程遗留的更大游标（宿主重启导致序号归零），自动重置为 0 重放当前缓冲。

        :param after_id: 客户端上报的游标序号。
        :return: 归一化后的有效游标序号。
        """
        with self._event_lock:
            return 0 if after_id > self._event_seq else after_id

    def wait_events(self, after_id: int, timeout: float = SSE_KEEPALIVE_SECONDS) -> list[dict]:
        """读取大于 after_id 的缓冲事件；为空时等待新事件或心跳超时。

        :param after_id: 已消费的最后事件序号。
        :param timeout: 最长等待秒数。
        :return: 新事件列表（超时无新事件返回空列表）。
        """
        with self._event_cond:
            items = [item for item in self._events if item['id'] > after_id]
            if items:
                return items
            self._event_cond.wait(timeout=timeout)
            return [item for item in self._events if item['id'] > after_id]

    def _persist(self) -> None:
        atomic_json(self.root / 'state.json', self.state)

    def _record(self, operation: dict) -> None:
        appended_phase = None
        with self.lock:
            path = self.root / 'operations' / operation['operation_id'] / 'operation.json'
            # 控制线程和抢占流程单独写入单向撤销标记，执行或后台线程的旧快照绝不能把它们覆盖回 False。
            if path.exists():
                stored = self._operation(operation['operation_id'])
                if stored.get('cancel_requested') is True:
                    operation['cancel_requested'] = True
                if stored.get('node_prefetch_cancelled') is True:
                    operation['node_prefetch_cancelled'] = True
            # 所有阶段写入（含宿主恢复回调直接改 phase）都经过这里；排空等待会反复写同一阶段，只在变化时追加步骤。
            steps = operation.setdefault('steps', [])
            if not steps or steps[-1]['phase'] != operation['phase']:
                steps.append({'phase': operation['phase'], 'at': utc_now()})
                del steps[:-STEP_LIMIT]
                appended_phase = operation['phase']
            atomic_json(path, operation)
            self._persist()
        if appended_phase is not None:
            level, text = _PHASE_EVENTS.get(appended_phase, ('info', f'进入阶段：{appended_phase}'))
            if appended_phase == 'draining' and operation.get('fast_transition'):
                text = '暂停新接单并关闭进行中的推理连接'
            elif appended_phase in ('failed', 'restored', 'reconcile') and operation.get('error'):
                text = f"{text}：{operation['error']}"
            self.emit_event(appended_phase, level, text, operation_id=operation['operation_id'])

    def _merge_operation_fields(self, identifier: str, fields: dict) -> dict | None:
        """在状态锁内重读最新操作文件并仅合并指定字段，避免后台线程覆盖并发写回。

        :param identifier: 目标操作 UUID。
        :param fields: 仅需更新的字段映射。
        :return: 合并并落盘后的最新操作字典；文件不存在时返回 None。
        """
        with self.lock:
            path = self.root / 'operations' / identifier / 'operation.json'
            if not path.exists():
                return None
            latest = self._operation(identifier)
            for key, value in fields.items():
                if key in ('cancel_requested', 'node_prefetch_cancelled') and latest.get(key) is True:
                    continue
                latest[key] = copy.deepcopy(value)
            latest['updated_at'] = utc_now()
            atomic_json(path, latest)
            return latest

    def _operation(self, identifier: str) -> dict:
        if not isinstance(identifier, str) or str(uuid.UUID(identifier)) != identifier:
            raise ValueError('操作身份无效')
        return strict_json(safe_read(self.root / 'operations' / identifier / 'operation.json', STATE_LIMIT, private=True), STATE_LIMIT)

    def load_release(self, release: str, expected: str | None = None) -> dict:
        """按精确标签和签名复核缓存发行。

        :param release: 精确标签。
        :param expected: 可选冻结清单 SHA256。
        :return: 已验证合同。
        """
        if not isinstance(release, str) or not RELEASE_RE.fullmatch(release):
            raise ValueError('发行标签无效')
        folder = self.root / 'releases' / release
        raw = safe_read(folder / 'system-release.json')
        if expected and hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('发行清单与冻结摘要不符')
        signature = safe_read(folder / 'system-release.sig', 64)
        identity = hashlib.sha256(raw + signature).hexdigest()
        cached = self._verified.get(release)
        if cached and cached[0] == identity:
            self._migration_assets(cached[1])
            return copy.deepcopy(cached[1])
        value = validate_release(verify_signed(raw, signature, self.policy['public_key']))
        if value['release'] != release:
            raise ValueError('缓存发行标签与清单不符')
        if value['schema_version'] > self.policy['schema_version']:
            raise ValueError('当前更新底座需要接入数据库迁移能力')
        self._migration_assets(value)
        self._verified[release] = (identity, copy.deepcopy(value))
        return value

    def releases(self) -> dict:
        """返回脱敏的已验证版本缓存及最近检查状态。

        :return: 版本目录。
        """
        with self.lock:
            fresh = True
            try:
                validate_index(self.state.get('catalog', {}))
            except ValueError:
                fresh = False
            rows = []
            for entry in sorted(self.state.get('catalog', {}).get('releases', []), key=lambda item: item['sequence'], reverse=True)[:8]:
                try:
                    value = self.load_release(entry['release'], entry['manifest']['sha256'])
                    compatible = compatible_data(self.state['current']['release']['data_compatibility'], value['data_compatibility'])
                    compatible = compatible and compatible_scratchpad(self.state['current']['release'], value)
                    reason = None if compatible else 'data_contract_unverified'
                    migrations = []
                    if value['schema_version'] == 2:
                        assets = self._migration_assets(value)
                        migrations = [{'database': name, 'target_version': item['version'], 'steps': len(item['steps'])}
                            for name, item in assets['plan']['databases'].items()]
                        try:
                            self._migration_path(self.state['current'], value)
                        except (ValueError, OSError):
                            compatible, reason = False, 'migration_evidence_missing'
                    rows.append({'release': value['release'], 'sequence': value['sequence'],
                        'published_at': value['published_at'], 'changes': value['changes'],
                        'manifest_sha256': entry['manifest']['sha256'],
                        'data_compatible': compatible, 'compatibility_reason': reason, 'migrations': migrations,
                        'account_changed': account_rebuild_required(self.state['current']['selection']['account'], value['account'])})
                except (ValueError, OSError):
                    continue
            return {'releases': rows, 'fresh': fresh, 'checking': self.checking, 'checked_at': self.state.get('checked_at'),
                'check_error': self.state.get('check_error') or (None if fresh else '版本目录待重新检查，已安装版本继续保留')}

    def _migration_assets(self, release: dict, folder: Path | None = None) -> dict:
        if release['schema_version'] == 1:
            return {}
        folder = folder or self.root / 'releases' / release['release']
        values = {}
        for field in ('plan', 'evidence'):
            asset = release['migrations'][field]
            raw = safe_read(folder / asset['name'])
            if len(raw) != asset['size'] or hashlib.sha256(raw).hexdigest() != asset['sha256']:
                raise ValueError('迁移附件来源或摘要失效')
            values[field] = strict_json(raw)
        validate_migration_plan(values['plan'], release)
        validate_migration_evidence(values['evidence'], release)
        return values

    def _migration_path(self, original: dict, target: dict) -> None:
        evidence = self._migration_assets(target)['evidence']
        if all(original['release']['data_compatibility'][name]['contract'] == target['data_compatibility'][name]['contract']
                for name in ('bench', 'gateway')):
            return
        source = next((item for item in evidence['sources'] if item['release'] == original['release']['release']), None)
        raw = safe_read(self.root / 'releases' / original['release']['release'] / 'system-release.json')
        if (not source or source['manifest_sha256'] != hashlib.sha256(raw).hexdigest()
                or source['control_digest'] != original['selection']['control']['config_digest']
                or any(source['contracts'][name] != original['release']['data_compatibility'][name]['contract'] for name in ('bench', 'gateway'))):
            raise ValueError('此来源版本缺少真实迁移演练证据')

    def status(self) -> dict:
        """读取安装和操作状态，重启后仍能继续展示。

        :return: 公开管理状态。
        """
        with self.lock:
            operation = self._operation(self.state['last_operation']) if self.state.get('last_operation') else None
            if (operation and self.state.get('active_operation') == operation['operation_id']
                    and operation['phase'] == 'committing' and operation.get('release_started') is True
                    and (self.worker is None or not self.worker.is_alive())):
                # 终态与对账连续写盘失败后工作线程已退出，直接投影为对账态以便控制台触发恢复入口。
                operation = {**operation, 'phase': 'reconcile',
                    'error': operation.get('error') or '新版本已开放接单，终态记录保存失败需要对账'}
            current = self.state['current']
            history = [{'release': item['release']['release'],
                'manifest_sha256': hashlib.sha256(safe_read(self.root / 'releases' / item['release']['release'] / 'system-release.json')).hexdigest(),
                'installed_at': item.get('installed_at'),
                'rollback_available': compatible_data(item['release']['data_compatibility'], current['release']['data_compatibility'])
                    and compatible_scratchpad(current['release'], item['release'])}
                for item in self.state['history'][:8]]
            return {'installed': True, 'revision': self.state['revision'],
                'deployment': self.policy['deployment'], 'current_release': current['release']['release'],
                'components': {role: {key: value for key, value in entry.items() if key in ('release', 'reference', 'content_sha256')}
                    for role, entry in current['selection'].items()},
                'operation': self._public_operation(operation) if operation else None,
                'staged_updates': True, 'prepared_candidate': self._prepared_candidate(operation),
                'account_rollout': self._public_rollout(),
                'busy': bool(self.state.get('active_operation')), 'history': history,
                'checked_at': self.state.get('checked_at'), 'check_error': self.state.get('check_error'),
                'migration_capability': self.policy['schema_version'] == 2}

    def _prepared_candidate(self, operation: dict | None) -> dict | None:
        """从当前修订投影已完成的准备操作。@param operation 最近的持久操作。@return 可消费的候选摘要。"""
        if (not operation or operation['phase'] != 'prepared'
                or operation['revision'] != self.state['revision']):
            return None
        return {'operation_id': operation['operation_id'], 'target_release': operation['target_release'],
            'manifest_sha256': operation['request']['target_manifest_sha256'],
            'fast_transition': operation.get('fast_transition') is True}

    def _public_operation(self, operation: dict) -> dict:
        return {key: copy.deepcopy(operation.get(key)) for key in ('operation_id', 'action', 'phase', 'created_at',
            'updated_at', 'target_release', 'error', 'blockers', 'cancel_requested', 'cleanup', 'environment_results',
            'database_snapshot', 'database_migrations', 'cluster_nodes', 'control_health',
            'fast_transition', 'admission_blocked_at', 'admission_reopened_at', 'steps', 'download_progress')}

    def _current_rollout(self) -> dict | None:
        identifier = self.state.get('account_rollout_operation')
        if identifier:
            operation = self._operation(identifier)
            if operation['selected']['release']['release'] == self.state['current']['release']['release']:
                return operation
        return None

    def _public_rollout(self) -> dict | None:
        operation = self._current_rollout()
        if not operation or not operation.get('admission_reopened_at'):
            return None
        result = {'operation_id': operation['operation_id'], 'target_release': operation['target_release'],
            'accounts': list(operation['account_rollout'].values())}
        kernel = operation.get('tui_kernel')
        if kernel:
            result['tui_kernel'] = ('active' if 'applied' in kernel else
                'needs_check' if kernel.get('error') else 'waiting')
        return result

    @staticmethod
    def _kernel_rollout_ready(operation: dict) -> bool:
        kernel = operation.get('tui_kernel')
        return bool(kernel and 'applied' not in kernel and all(item['state'] in ('updated', 'stopped')
            for item in operation['account_rollout'].values()))

    def _pending_tui_kernel(self, selected: dict) -> dict | None:
        with self.lock:
            previous = self._current_rollout()
            if previous and previous['selected']['selection']['account'] == selected['selection']['account']:
                kernel = previous.get('tui_kernel')
                if kernel and 'applied' not in kernel:
                    # 仅更换控制镜像时，沿用原账号制品作业及已冻结的活动选择。
                    return {key: value for key, value in kernel.items() if key != 'error'} | {'inherited': True}
        return None

    def _start_rollout(self) -> None:
        with self.lock:
            if self.state.get('active_operation') or (self.rollout_worker and self.rollout_worker.is_alive()):
                return
            operation = self._current_rollout()
            if not operation or not operation.get('admission_reopened_at'):
                return
            accounts = operation['account_rollout'].values()
            if (any(item['state'] in ('queued', 'updating') for item in accounts)
                    or self._kernel_rollout_ready(operation)):
                self.rollout_worker = threading.Thread(target=self._run_rollout, daemon=True, name='v3-update-account-rollout')
                self.rollout_worker.start()
            elif self.rollout_retry is None and any(self._waiting_for_rollout(item) for item in accounts):
                self.rollout_retry = threading.Timer(ACCOUNT_ROLLOUT_RETRY_SECONDS, self._retry_account_rollout,
                    args=(operation['operation_id'],))
                self.rollout_retry.daemon = True
                self.rollout_retry.start()

    @staticmethod
    def _waiting_for_rollout(item: dict) -> bool:
        """只续办已确认的临时等待，来源异常保留人工核对。@param item 原账号进度。@return 是否可再次尝试。"""
        return item['state'] == 'waiting'

    def _retry_account_rollout(self, identifier: str) -> None:
        """按当前原操作重排临时等待，保持已完成账号及其他维护归属。@param identifier 原操作。@return 无。"""
        with self.lock:
            timer = self.rollout_retry
            self.rollout_retry = None
            if timer is not None:
                timer.cancel()
            operation = self._current_rollout()
            if (not self.state.get('active_operation') and operation and operation['operation_id'] == identifier
                    and operation.get('admission_reopened_at')):
                # 保留原操作与账号代次，正常业务和其他账号始终可前进。
                waiting = [item for item in operation['account_rollout'].values() if self._waiting_for_rollout(item)]
                for item in waiting:
                    item.update(state='queued', error=None)
                if waiting:
                    self._record(operation)
            self._start_rollout()

    def _run_rollout(self) -> None:
        completed = False
        try:
            while True:
                with self.lock:
                    operation = self._current_rollout()
                    if self.state.get('active_operation') or not operation:
                        completed = True
                        return
                    item = next((value for value in operation['account_rollout'].values()
                        if value['state'] in ('queued', 'updating')), None)
                    if item is None:
                        if not self._kernel_rollout_ready(operation):
                            completed = True
                            return
                        self.activating_tui_kernel = True
                    else:
                        item.update(state='updating', error=None)
                        self._record(operation)
                if item is None:
                    self._activate_rolled_out_kernel(operation)
                    completed = True
                    return
                wait_reason = None
                gateway_account_id = item.get('gateway_account_id')
                with self.lock:
                    blue_active = (
                        isinstance(gateway_account_id, int)
                        and gateway_account_id in self.draining_active_accounts
                    )
                if blue_active:
                    # 蓝组仍有该账号在途请求时延后滚动，避免绿组抢占排他租约打断蓝组长流。
                    state, error = 'waiting', '等待原控制槽位在途请求收口，随后自动续办'
                else:
                    try:
                        result = self.backend.rollout_environment(operation, item)
                        state = result.get('state')
                        if result.get('environment_id') != item['environment_id'] or state not in ('updated', 'stopped', 'waiting', 'needs_check'):
                            raise ValueError('账号更新回执无效')
                        error = {'waiting': '账号仍有活动或维护占用', 'needs_check': '账号归属或重建结果待核对'}.get(state)
                        if state == 'needs_check' and isinstance(result.get('error'), str) and result['error'].strip():
                            error = result['error'].strip()[:160]
                        if state == 'waiting' and 'tui_receipt' in (result.get('wait_reason'), item.get('wait_reason')):
                            wait_reason, error = 'tui_receipt', '等待原 V2 工具轮或账号活动收口，随后自动续办'
                    except Exception:
                        state, error = 'needs_check', '账号更新结果待核对，可重试'
                with self.lock:
                    current = self._current_rollout()
                    if current and current['operation_id'] == operation['operation_id']:
                        current['account_rollout'][item['environment_id']].update(state=state, error=error, wait_reason=wait_reason)
                        self._record(current)
                account_name = item.get('name') or item['environment_id'][:8]
                rollout_messages = {
                    'updated': ('success', f'账号 {account_name} 已更新至新镜像'),
                    'stopped': ('info', f'账号 {account_name} 保持原停机状态'),
                    'waiting': ('info', f'账号 {account_name} 正忙，稍后自动续办'),
                    'needs_check': ('warning', f'账号 {account_name} 更新结果待核对'),
                }
                level, text = rollout_messages.get(state, ('info', f'账号 {account_name} 状态：{state}'))
                self.emit_event('rollout', level, text, operation_id=operation['operation_id'])
        finally:
            with self.lock:
                self.activating_tui_kernel = False
                self.rollout_worker = None
                if completed:
                    self._start_rollout()

    def _activate_rolled_out_kernel(self, operation: dict) -> None:
        kernel = copy.deepcopy(operation['tui_kernel'])
        accounts = operation['account_rollout']
        retry = next((item for item in accounts.values() if item['state'] == 'stopped'), None)
        failed_env_id: str | None = None
        try:
            remaining = self.backend.tui_kernel_rollout_blockers(kernel)
            if remaining:
                retry = next((accounts[key] for key in remaining if key in accounts), retry)
                raise ValueError('原账号 sender 仍在运行，待停止或换版后重试 V2 内核激活')
            kernel['applied'] = self.backend.update_tui_kernel(kernel, 'apply')['selection']
            kernel.pop('error', None)
        except Exception as error:
            # 沿用账号重试入口。已完成的重建按原代次核验回执后可继续激活。
            kernel['error'] = str(error) if isinstance(error, (ValueError, TimeoutError)) else 'V2 内核激活待核对'
            target = retry or next(iter(accounts.values()))
            failed_env_id = target['environment_id']
        # 锁内重读最新 operation.json 仅合并 tui_kernel 与受影响账号项，绝不覆盖并发完成的异步 cleanup 回执。
        with self.lock:
            latest = self._operation(operation['operation_id'])
            latest['tui_kernel'] = kernel
            if failed_env_id is not None and failed_env_id in (latest.get('account_rollout') or {}):
                latest['account_rollout'][failed_env_id].update(state='needs_check', error=kernel['error'])
            latest['updated_at'] = utc_now()
            self._record(latest)

    def retry_account(self, identifier: str, body: dict) -> dict:
        """重试已生效版本下的单个环境。@param identifier 原更新操作。@param body 当前修订和环境 ID。@return 后台状态。"""
        if set(body) != {'expected_revision', 'environment_id'}:
            raise ValueError('账号重试参数无效')
        with self.lock:
            operation = self._current_rollout()
            if (self.state.get('active_operation') or self.state['revision'] != body['expected_revision']
                    or not operation or operation['operation_id'] != identifier or not operation.get('admission_reopened_at')):
                raise UpdateConflict('当前版本或账号更新操作已经变化')
            environment_id = body['environment_id']
            item = operation['account_rollout'].get(environment_id) if isinstance(environment_id, str) else None
            if not item or item.get('retryable') is False or item['state'] not in ('waiting', 'needs_check'):
                raise UpdateConflict('账号当前无需重试')
            item.update(state='queued', error=None)
            self._record(operation)
            self._start_rollout()
            return self._public_rollout()

    def operation(self, identifier: str) -> dict:
        """读取指定操作的脱敏进度。

        :param identifier: 原操作 UUID。
        :return: 原操作公开状态。
        """
        with self.lock:
            return self._public_operation(self._operation(identifier))

    def _download_release(self, entry: dict) -> None:
        folder = self.root / 'releases' / entry['release']
        if folder.exists():
            self.load_release(entry['release'], entry['manifest']['sha256'])
            return
        raw = fetch_bytes(f'{DOWNLOAD_ROOT}/{entry["release"]}/system-release.json', MANIFEST_LIMIT)
        signature = fetch_bytes(f'{DOWNLOAD_ROOT}/{entry["release"]}/system-release.sig', 64)
        if len(raw) != entry['manifest']['size'] or hashlib.sha256(raw).hexdigest() != entry['manifest']['sha256']:
            raise ValueError('版本目录与发行清单摘要不符')
        value = validate_release(verify_signed(raw, signature, self.policy['public_key']))
        if value['release'] != entry['release'] or value['sequence'] != entry['sequence']:
            raise ValueError('版本目录与发行清单身份不符')
        temporary = folder.with_name('.' + folder.name + '-' + uuid.uuid4().hex)
        temporary.mkdir(mode=0o700)
        atomic_text(temporary / 'system-release.json', raw.decode())
        descriptor = os.open(temporary / 'system-release.sig', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(signature)
            stream.flush()
            os.fsync(stream.fileno())
        if value['schema_version'] == 2:
            for field in ('plan', 'evidence'):
                asset = value['migrations'][field]
                body = fetch_bytes(f'{DOWNLOAD_ROOT}/{entry["release"]}/{asset["name"]}', MANIFEST_LIMIT)
                if len(body) != asset['size'] or hashlib.sha256(body).hexdigest() != asset['sha256']:
                    raise ValueError('迁移附件与受信摘要不符')
                atomic_text(temporary / asset['name'], body.decode())
            self._migration_assets(value, temporary)
        os.rename(temporary, folder)
        directory = directory_fd(folder.parent)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def check(self) -> dict:
        """后台获取同一 commit 的签名目录，安装版本保持原状。

        :return: 检查已登记状态。
        """
        with self.lock:
            if self.checking:
                return {'checking': True}
            self.checking = True
        def worker():
            try:
                channel = 'updates/v3-migrations' if self.policy['schema_version'] == 2 else 'updates/v3'
                reference = strict_json(fetch_bytes(f'https://api.github.com/repos/{REPOSITORY}/git/ref/heads/{channel}', 65536))
                commit = reference.get('object', {}).get('sha', '')
                if not re.fullmatch(r'[a-f0-9]{40}', commit):
                    raise ValueError('版本目录提交身份无效')
                raw = fetch_repository_file('index.json', commit, INDEX_LIMIT)
                signature = fetch_repository_file('index.sig', commit, 64)
                with self.lock:
                    highest = self.state.get('catalog', {}).get('sequence')
                value = validate_index(verify_signed(raw, signature, self.policy['public_key'], INDEX_LIMIT), highest)
                # 新目录只在所有列出清单验签完成后提交，半批失败沿用旧目录。
                for entry in value['releases']:
                    self._download_release(entry)
                with self.lock:
                    self.state.update(catalog=value, check_error=None, checked_at=utc_now())
                    self._persist()
            except Exception:
                with self.lock:
                    self.state.update(check_error='版本检查失败，保留上次已验证结果', checked_at=utc_now())
                    self._persist()
            finally:
                with self.lock:
                    self.checking = False
        threading.Thread(target=worker, daemon=True, name='v3-update-check').start()
        return {'checking': True}

    def submit(self, action: str, body: dict) -> dict:
        """原子登记冻结操作，后续异步执行实际副作用。

        :param action: prepare、install 或 rollback。
        :param body: 严格冻结请求。
        :return: 操作公开状态。
        """
        if action not in ('prepare', 'install', 'rollback'):
            raise ValueError('更新动作无效')
        validate_operation(body)
        prepared_id = body.get('prepared_operation_id')
        if prepared_id is not None and action != 'install':
            raise ValueError('仅安装可消费已准备候选')
        with self._retention_change():
            path = self.root / 'operations' / body['operation_id'] / 'operation.json'
            if path.exists():
                previous = self._operation(body['operation_id'])
                if previous['request'] != body or previous['action'] != action:
                    raise UpdateConflict('同一操作身份已经绑定其他参数')
                if previous.get('completion_revision') and previous['completion_revision'] != self.state['revision']:
                    raise UpdateConflict('旧操作后现场版本已经变化')
                return self._public_operation(previous)
            if (self.state.get('active_operation') or self.activating_tui_kernel
                    or body['expected_revision'] != self.state['revision']):
                raise UpdateConflict('平台现场版本已经变化，请刷新后确认')
            if action in ('install', 'rollback') and self._blue_drain_in_progress():
                raise UpdateConflict('上一轮蓝绿切流的旧槽仍在排空退场，请等待旧槽退场完成后再试')
            if action != 'rollback':
                catalog = validate_index(self.state.get('catalog', {}))
                if not any(entry['release'] == body['target_release'] and entry['manifest']['sha256'] == body['target_manifest_sha256']
                        for entry in catalog['releases']):
                    raise ValueError('目标版本不在当前受信目录中，请重新检查版本')
            target = self.load_release(body['target_release'], body['target_manifest_sha256'])
            original = copy.deepcopy(self.state['current'])
            if not compatible_scratchpad(original['release'], target):
                raise ValueError('CLI临时文件布局不兼容，请先安装兼容版本并选择具备恢复能力的回退目标')
            selected = {'release': target, 'selection': {role: copy.deepcopy(target[role]) for role in ('control', 'account')}}
            if action == 'rollback':
                stored = next((item for item in self.state['history'] if item['release']['release'] == target['release']), None)
                if not stored or not compatible_data(target['data_compatibility'], original['release']['data_compatibility']):
                    raise ValueError('当前数据合同不允许回退到所选版本')
                selected = copy.deepcopy(stored)
            elif not compatible_data(original['release']['data_compatibility'], target['data_compatibility']):
                raise ValueError('本版本涉及不兼容数据迁移，需要专项维护')
            elif target['schema_version'] == 2:
                self._migration_path(original, target)
            if action != 'rollback' and not account_rebuild_required(original['selection']['account'], target['account']):
                selected['selection']['account'] = copy.deepcopy(original['selection']['account'])
            if prepared_id is not None:
                last_id = self.state.get('last_operation')
                prepared = self._operation(last_id) if last_id == prepared_id else None
                if (self._prepared_candidate(prepared) is None or prepared['selected'] != selected
                        or prepared['request']['target_manifest_sha256'] != body['target_manifest_sha256']):
                    raise UpdateConflict('已准备候选已经变化，请重新下载更新')
            if (action != 'prepare' and selected['release']['release'] == original['release']['release']
                    and selected['selection'] == original['selection']):
                raise UpdateConflict('目标组合已经安装')
            previous_operation = self.state.get('last_operation')
            revision = str(uuid.uuid4())
            operation = {'schema_version': 1, 'operation_id': body['operation_id'], 'action': action,
                'request': copy.deepcopy(body), 'target_release': target['release'], 'target': target,
                'original': original, 'selected': selected, 'revision': revision,
                'epoch': str(uuid.uuid4()), 'phase': 'preparing', 'created_at': utc_now(), 'updated_at': utc_now(),
                'error': None, 'blockers': [], 'cancel_requested': False, 'node_backup_requested': False, 'image_acquisitions': {}}
            if prepared_id is not None:
                if 'prepared_images' in prepared:
                    operation['prepared_images'] = prepared['prepared_images']
                if 'candidate_configuration' in prepared:
                    operation['prepared_configuration'] = prepared['candidate_configuration']
            folder = path.parent
            folder.mkdir(mode=0o700)
            # 新操作替换 last_operation 前，立即对后台预取持久化单向撤销标记，确保崩溃恢复或迟到容器都能及时收口。
            previous_prefetch = self.state.get('active_prefetch_operation')
            if previous_prefetch:
                self._merge_operation_fields(previous_prefetch, {'node_prefetch_cancelled': True})
            self.state.update(revision=revision, active_operation=body['operation_id'], last_operation=body['operation_id'])
            self._record(operation)
            self.worker = threading.Thread(target=self._execute, args=(operation, previous_operation),
                daemon=True, name='v3-system-install')
            self.worker.start()
            return self._public_operation(operation)

    def _is_prefetch_cancelled(self, identifier: str) -> bool:
        with self.lock:
            if self.state.get('active_prefetch_operation') != identifier:
                return True
            try:
                stored = self._operation(identifier)
            except (OSError, ValueError):
                return True
            return stored.get('node_prefetch_cancelled') is True or stored.get('cancel_requested') is True

    def _stop_active_prefetch(self) -> None:
        """在锁外安全收口后台节点预取线程与容器，仅在确认清理成功后释放持久归属。

        :return: None。
        """
        with self.lock:
            identifier = self.state.get('active_prefetch_operation')
            worker = self.prefetch_worker
            if identifier:
                self._merge_operation_fields(identifier, {'node_prefetch_cancelled': True})
        if not identifier and (worker is None or not worker.is_alive()):
            return
        # 运行期先由预取线程自行观察撤销标记并单口删容器，抢占方只等待退出；退出后（或重启无线程时）再做最终复查。
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=PREFETCH_JOIN_TIMEOUT_SECONDS)
            if worker.is_alive():
                raise ValueError('后台远程节点预取尚未收口，请稍后重试')
        cancel_fn = getattr(self.backend, 'cancel_node_prefetch', None)
        if identifier and cancel_fn is not None:
            try:
                snapshot = self._operation(identifier)
                cancel_fn(snapshot, lambda: self._merge_operation_fields(identifier, {'node_prefetch_cancelled': True}))
            except FileNotFoundError:
                pass
        # 仅在确认遗留预取容器清理成功后，再将残留的 cluster_nodes.phase='prefetching' 合并为 cancelled 并释放归属。
        if identifier:
            try:
                latest = self._operation(identifier)
                nodes_state = latest.get('cluster_nodes')
                if isinstance(nodes_state, dict) and nodes_state.get('phase') == 'prefetching':
                    self._merge_operation_fields(identifier, {
                        'cluster_nodes': {'phase': 'cancelled', 'nodes': nodes_state.get('nodes', [])},
                    })
            except (OSError, ValueError):
                pass
        with self._retention_change():
            if self.state.get('active_prefetch_operation') == identifier:
                self.state['active_prefetch_operation'] = None
                self._persist()

    def _start_background_prefetch(self, identifier: str, selected: dict) -> None:
        """中央镜像已准备完毕后，在受管后台线程异步预取远程节点，不阻塞中央进入待重启。"""
        prefetch_nodes = getattr(self.backend, 'prefetch_nodes', None)
        if prefetch_nodes is None:
            return

        def run() -> None:
            try:
                if self._is_prefetch_cancelled(identifier):
                    return
                op_copy = self._operation(identifier)

                def save_progress() -> None:
                    fields = {key: op_copy[key] for key in (
                        'cluster_nodes', 'node_prefetch_image', 'node_prefetch_records', 'node_prefetch_cancelled')
                        if key in op_copy}
                    if fields:
                        self._merge_operation_fields(identifier, fields)

                def emit_progress(step: str, level: str, message: str) -> None:
                    self.emit_event(step, level, message, operation_id=identifier)

                try:
                    prefetch_nodes(op_copy, selected, save_progress,
                        lambda: self._is_prefetch_cancelled(identifier), emit=emit_progress)
                except TypeError as error:
                    if 'emit' not in str(error):
                        raise
                    prefetch_nodes(op_copy, selected, save_progress, lambda: self._is_prefetch_cancelled(identifier))
            except Exception as error:
                _LOG.warning('后台节点预取未完成 operation=%s error_type=%s', identifier, type(error).__name__)
                try:
                    current = self._operation(identifier)
                    existing_nodes = (current.get('cluster_nodes') or {}).get('nodes', [])
                    if current.get('node_prefetch_cancelled') is not True:
                        self._merge_operation_fields(identifier, {
                            'cluster_nodes': {'phase': 'failed', 'nodes': existing_nodes}})
                except (OSError, ValueError):
                    pass
                self.emit_event('node', 'warning', '远程节点后台预取未完成，切换后将独立同步', operation_id=identifier)
            finally:
                with self._retention_change():
                    if self.state.get('active_prefetch_operation') == identifier:
                        self.state['active_prefetch_operation'] = None
                        self._persist()
                    if self.prefetch_worker is threading.current_thread():
                        self.prefetch_worker = None

        with self.lock:
            self.prefetch_worker = threading.Thread(target=run, daemon=True, name='v3-node-prefetch')
            self.prefetch_worker.start()

    def _phase(self, operation: dict, phase: str, **fields) -> None:
        with self.lock:
            operation.update(phase=phase, updated_at=utc_now(), **fields)
            self._record(operation)

    def _cancelled(self, operation: dict) -> bool:
        with self.lock:
            return self._operation(operation['operation_id']).get('cancel_requested') is True

    def _finish(self, operation: dict, phase: str, **fields) -> None:
        with self._retention_change():
            if phase in ('cancelled', 'failed', 'restored') and (operation.get('cluster_nodes') or {}).get('phase') == 'background':
                operation.pop('cluster_nodes')
            self.state['active_operation'] = None
            operation['completion_revision'] = self.state['revision']
            self._phase(operation, phase, **fields)

    def _blue_drain_in_progress(self) -> bool:
        """检查上一轮蓝绿切流的旧槽是否仍在排空退场，防止连续安装复用或误毁正在排空的旧槽。

        :return: 存在活跃排空线程或持久化 `draining_slot` 容器仍在运行（或归属无法确认）时为 True。
        """
        with self.lock:
            if self.blue_drain_worker is not None and self.blue_drain_worker.is_alive():
                return True
        gate_dir = getattr(self.backend, 'gate', None) or (self.root / 'gate')
        try:
            upstream = read_ingress_upstream(gate_dir)
        except Exception:
            return True
        draining_slot = upstream.get('draining_slot') if isinstance(upstream, dict) else None
        if draining_slot not in ('blue', 'green'):
            return False
        active_slot = upstream.get('active_slot')
        slot_controls_fn = getattr(self.backend, 'slot_controls', None)
        running = True
        if callable(slot_controls_fn):
            try:
                controls = slot_controls_fn(draining_slot, require_both=False)
                running = any((item.get('State') or {}).get('Running') for item in (controls or {}).values())
            except Exception:
                running = True
        if active_slot in ('blue', 'green') and active_slot != draining_slot:
            # 若原排空线程因临时故障退出或更新器重启，自动补启后台排空收口，避免后续安装持续卡在 409。
            self._start_blue_drain(draining_slot, active_slot)
            return True
        return running

    def _wait_source_orchestrator_quiesced(self, source_slot: str, *, timeout: float) -> None:
        """等待并实证确认原槽位编排后台调度与非流长任务均已静止。

        :param source_slot: 待确认静止的原槽位名。
        :param timeout: 最长等待秒数。
        :return: None；未能在时限内确认静止时抛出 RuntimeError。
        """
        quiesce_fn = getattr(self.backend, 'wait_source_orchestrator_quiesced', None)
        if callable(quiesce_fn):
            quiesce_fn(source_slot, timeout=timeout)
        else:
            wait_source_orchestrator_quiesced(self.backend, source_slot, timeout=timeout)

    def _start_blue_drain(self, source_slot: str, target_slot: str) -> None:
        """启动后台蓝组排空观测线程：追踪旧槽活跃账号并在连接归零或宽限到期后优雅退场。

        :param source_slot: 退居排空的旧槽位名。
        :param target_slot: 当前活跃的新槽位名。
        :return: None。
        """
        drain_fn = getattr(self.backend, 'drain_retired_slot', None)
        if drain_fn is None:
            return
        with self.lock:
            if self.blue_drain_worker is not None and self.blue_drain_worker.is_alive():
                return

            def on_active_accounts(accounts: set[int]) -> None:
                freed = False
                rollout_id = None
                with self.lock:
                    prev = set(self.draining_active_accounts)
                    self.draining_active_accounts = set(accounts)
                    freed = bool(prev - self.draining_active_accounts)
                    if freed:
                        current = self._current_rollout()
                        rollout_id = current['operation_id'] if current else None
                if freed and rollout_id:
                    self._retry_account_rollout(rollout_id)

            def run() -> None:
                try:
                    drain_fn(
                        source_slot,
                        target_slot,
                        on_active_accounts=on_active_accounts,
                        stop_event=self.blue_drain_stop,
                    )
                except Exception as error:
                    _LOG.warning('后台旧槽排空退场观测异常 slot=%s error_type=%s', source_slot, type(error).__name__)
                finally:
                    with self.lock:
                        self.draining_active_accounts.clear()
                        self.blue_drain_worker = None
                    self._start_rollout()

            self.blue_drain_worker = threading.Thread(target=run, daemon=True, name='v3-update-blue-drain')
            self.blue_drain_worker.start()

    def _allow_offline_fallback(self, operation: dict, reason: str, *, require_space_check: bool) -> bool:
        """统一收口蓝绿转离线出口：蓝绿部署降级前先预检离线快照空间，空间不足直接中止保持在线。

        :param operation: 当前更新操作记录。
        :param reason: 本次降级离线的中文原因。
        :param require_space_check: 已处于蓝绿拓扑时为 True，防止先停服砍流才发现空间不足失败。
        :return: True 表示允许进入离线路径；False 表示已直接 `failed` 安全中止并保持原槽在线。
        """
        if require_space_check:
            space_fn = getattr(self.backend, 'offline_snapshot_space_ok', None)
            if callable(space_fn):
                space_ok, space_reason = space_fn(operation)
                if not space_ok:
                    abort_msg = f'需要转入离线迁移（{reason}），但离线快照空间预检未通过（{space_reason}），已安全中止并保持原槽在线'
                    _LOG.warning('蓝绿降级离线前空间预检失败，安全中止保持在线 op=%s reason=%s',
                        operation['operation_id'], abort_msg)
                    self._finish(operation, 'failed', error=abort_msg[:300])
                    return False
        operation['bluegreen_fallback_reason'] = str(reason)[:300]
        _LOG.info('安装操作按预期转入离线迁移路径 op=%s reason=%s', operation['operation_id'], operation['bluegreen_fallback_reason'])
        self._record(operation)
        return True

    def _reconcile_committed_bluegreen_state(self, operation: dict, reopened: str) -> dict:
        """在 `_retention_change()` 锁内幂等补齐已提交蓝绿操作的 `current`/`history`/`account_rollout_operation`。

        修复 `operation.json` 与 `state.json` 双写间隔单次或连续中断导致安装状态失同步的问题。
        :param operation: 已持久 `release_started=True` 的蓝绿操作记录。
        :param reopened: 对外恢复接单时间戳。
        :return: 合并了最新已提交 `selected` 的操作副本。
        """
        snapshot_op = copy.deepcopy(operation)
        committed_selected = copy.deepcopy(snapshot_op['selected'])
        if not committed_selected.get('installed_at'):
            committed_selected['installed_at'] = reopened
        if snapshot_op.get('after'):
            committed_selected['data_versions'] = snapshot_op['after']
        if (self.state['current'].get('release') != committed_selected['release']
                or self.state['current'].get('selection') != committed_selected['selection']):
            original_rel = snapshot_op['original']['release']['release']
            target_rel = committed_selected['release']['release']
            self.state['history'] = [
                snapshot_op['original'],
                *[
                    item for item in self.state['history']
                    if item['release']['release'] not in (target_rel, original_rel)
                ],
            ][:64]
            self.state['current'] = committed_selected
        if self.state.get('account_rollout_operation') != operation['operation_id']:
            if 'previous_rollout' not in snapshot_op:
                snapshot_op['previous_rollout'] = self.state.get('account_rollout_operation')
            self.state['account_rollout_operation'] = operation['operation_id']
        snapshot_op['selected'] = committed_selected
        return snapshot_op

    def _try_execute_bluegreen(self, operation: dict, selected: dict, inherited_kernel: dict | None) -> bool:
        """按三态准入结果执行路径 1（无停服蓝绿热切，含智能在线轻量 DDL）、合法离线降级或安全中止保持在线。

        仅结构性非蓝绿或经判定不适合在线的 DDL 迁移才返回 False 转入路径 2（离线迁移路径）；
        蓝绿部署遇运行期阻断、探针异常或非法决策时一律安全中止并保持原槽 100% 在线（返回 True）。
        :param operation: 当前更新操作记录。
        :param selected: 目标安装选择。
        :param inherited_kernel: 遗留待激活 V2 内核（如有）。
        :return: True 表示已由蓝绿路径完整接管终态（成功/失败/取消/对账）；False 表示转离线路径。
        """
        if operation.get('action') != 'install' or operation.get('rolling_accounts') is not True:
            return False
        can_fn = getattr(self.backend, 'can_bluegreen_cutover', None)
        if not callable(can_fn):
            return False
        plan = (
            self._migration_assets(operation['target'])['plan']
            if self.policy['schema_version'] == 2 and operation['target'].get('schema_version') == 2
            else None
        )
        verdict = can_fn(operation, selected, plan)
        if not isinstance(verdict, dict) or verdict.get('decision') not in ('bluegreen', 'offline', 'abort'):
            _LOG.warning('蓝绿准入返回无效决策，已安全中止并保持原服务在线 verdict=%r', verdict)
            self._finish(operation, 'failed', error='蓝绿准入判定返回无效结果，已安全中止并保持原服务在线')
            return True
        decision = verdict['decision']
        if decision == 'offline':
            reason = str(verdict.get('reason') or '转入离线迁移路径')[:300]
            if not self._allow_offline_fallback(
                operation, reason, require_space_check=verdict.get('source_slot') in ('blue', 'green')
            ):
                return True
            return False
        if decision == 'abort':
            reason = str(verdict.get('reason') or '蓝绿切流前校验未通过，原槽保持在线')[:300]
            _LOG.warning('蓝绿切流已安全中止并保持原槽在线 op=%s reason=%s', operation['operation_id'], reason)
            self._finish(operation, 'failed', error=reason)
            return True
        source_slot = verdict.get('source_slot')
        if source_slot not in ('blue', 'green'):
            _LOG.warning('蓝绿准入缺少有效活跃槽位，已安全中止保持在线 slot=%r', source_slot)
            self._finish(operation, 'failed', error='蓝绿准入缺少有效活跃槽位，已安全中止并保持原槽在线')
            return True
        target_slot = opposite_slot(source_slot)
        migration_mode = str(verdict.get('migration_mode') or 'zero')
        pending_migrations = verdict.get('pending_migrations') or {'bench': [], 'gateway': []}
        operation['bluegreen'] = {
            'source_slot': source_slot,
            'target_slot': target_slot,
            'phase': 'online_backup',
            'migration_mode': migration_mode,
            'decision_reason': str(verdict.get('reason') or '')[:300],
        }
        nodes = operation['before'].get('nodes', [])
        if nodes:
            operation['cluster_nodes'] = {'phase': 'background', 'nodes': [
                {'node_id': row['id'], 'name': row['name'], 'phase': 'background', 'running': False} for row in nodes]}
        self._record(operation)

        # 1. 在线 WAL 备份（蓝组全程 100% 在线），落盘独立 online-backup 目录不碰 database-snapshot。
        # 1.5 若存在待执行轻量兼容 DDL，在 online-backup 临时副本预演（写锁耗时 + 只增结构校验）通过后再对真库在线执行。
        try:
            self._phase(operation, 'snapshotting')
            backup = self.backend.online_backup_databases(operation)
            operation['online_backup'] = {'state': 'verified', 'completed_at': backup['completed_at']}
            self._record(operation)
            backup_dir = self.root / 'operations' / operation['operation_id'] / 'online-backup'
            inspect_fn = getattr(self.backend, 'inspect_online_migrations', None)
            if callable(inspect_fn):
                backup_check = inspect_fn(operation, selected, plan, database_dir=backup_dir)
            else:
                zero_ok = self.backend.zero_ddl_migrations_ok(operation, selected, plan, database_dir=backup_dir)
                backup_check = (
                    {'mode': 'zero', 'reason': '零迁移复核通过', 'pending': {'bench': [], 'gateway': []}}
                    if zero_ok
                    else {'mode': 'offline', 'reason': '在线热备期间数据库迁移台账变化，转入离线迁移路径', 'pending': {'bench': [], 'gateway': []}}
                )
            if backup_check['mode'] == 'abort':
                raise ValueError(backup_check.get('reason') or '在线热备迁移台账探针异常，原槽保持在线')
            if backup_check['mode'] == 'offline':
                raise FallbackToOfflinePath(backup_check.get('reason') or '在线热备期间数据库迁移台账变化，转入离线迁移路径')
            if backup_check['mode'] == 'online_candidate':
                operation['bluegreen']['phase'] = 'online_migrating'
                self._phase(operation, 'migrating')
                execute_fn = getattr(self.backend, 'execute_online_migrations', None)
                if not callable(execute_fn):
                    raise FallbackToOfflinePath('当前后端不支持在线 DDL 执行，转入离线迁移路径')
                execute_fn(
                    operation,
                    selected,
                    plan,
                    backup_check.get('pending') or pending_migrations,
                    lambda: self._record(operation),
                )
        except FallbackToOfflinePath as fallback_error:
            # 降级离线前先确认迁移容器收口并释放本次临时预演与在线热备目录；
            # 若容器收口未确认，保留操作归属进入 reconcile，严禁放任孤儿迁移容器或降级停服。
            cleanup_fn = getattr(self.backend, 'cleanup_online_migration_artifacts', None)
            if callable(cleanup_fn):
                try:
                    cleanup_fn(operation, include_backup=True)
                except Exception as cleanup_error:
                    _LOG.warning('降级离线前迁移容器收口失败，转入 reconcile op=%s error_type=%s',
                        operation['operation_id'], type(cleanup_error).__name__)
                    self._phase(operation, 'reconcile', error='在线迁移容器收口未确认，保留操作归属待对账')
                    return True
            operation.pop('bluegreen', None)
            operation.pop('online_backup', None)
            operation.pop('online_migrations', None)
            if not self._allow_offline_fallback(operation, str(fallback_error), require_space_check=True):
                return True
            return False
        except MigrationCleanupError as error:
            _LOG.warning('在线迁移容器未能确认收口，保留操作归属进入 reconcile op=%s reason=%s',
                operation['operation_id'], error)
            self._phase(operation, 'reconcile', error=str(error)[:300])
            return True
        except Exception as error:
            cleanup_fn = getattr(self.backend, 'cleanup_online_migration_artifacts', None)
            if callable(cleanup_fn):
                try:
                    cleanup_fn(operation, include_backup=False)
                except Exception as cleanup_error:
                    _LOG.warning('在线迁移失败后容器收口异常，保留操作归属进入 reconcile op=%s error_type=%s',
                        operation['operation_id'], type(cleanup_error).__name__)
                    self._phase(operation, 'reconcile', error='在线迁移容器收口未确认，保留操作归属待对账')
                    return True
            reason = str(error) if isinstance(error, (ValueError, TimeoutError)) else '在线热备或在线迁移失败，原槽保持在线运行'
            self._finish(operation, 'failed', error=reason[:300])
            return True

        if self._cancelled(operation):
            self._finish(operation, 'cancelled')
            return True

        # 2. 绿组 standby 预热 + 防火墙并集授权 + TUI 内核预入库（蓝组全程 100% 在线）。
        standby_started = False
        firewall_expanded = False
        holding = False
        blue_gw_drained = False
        blue_orch_drained = False
        kernel_applied_here = False
        kernel = None
        stage_thread = None
        stage_result: dict = {}
        try:
            operation['bluegreen']['phase'] = 'standby_warmup'
            self._phase(operation, 'switching')
            candidate = self.backend.prepare_standby_slot(operation, selected, source_slot, target_slot)
            standby_started = True
            kernel = self.backend.plan_tui_kernel(operation) or inherited_kernel
            if kernel:
                operation['tui_kernel'] = kernel
                self._record(operation)
                if not kernel.get('inherited'):
                    def run_kernel_stage() -> None:
                        try:
                            stage_result['selection'] = self.backend.update_tui_kernel(kernel, 'stage')['selection']
                        except BaseException as err:
                            stage_result['error'] = err

                    stage_thread = threading.Thread(target=run_kernel_stage, daemon=True, name='v3-tui-kernel-stage')
                    stage_thread.start()
            try:
                self.backend.wait_standby_ready(target_slot, time.monotonic() + CONTROL_HEALTH_TIMEOUT_SECONDS)
            finally:
                if stage_thread is not None:
                    stage_thread.join(timeout=125)
            if stage_thread is not None:
                if stage_thread.is_alive():
                    raise TimeoutError('中央 V2 内核入库超时，请核对更新状态')
                if 'error' in stage_result:
                    raise stage_result['error']
                kernel['staged'] = stage_result['selection']
                self._record(operation)

            union_containers = (
                list(self.backend.slot_controls(source_slot, require_both=False).values())
                + list(self.backend.slot_controls(target_slot, require_both=False).values())
            )
            self.backend.refresh_account_firewall(union_containers)
            firewall_expanded = True

            with self.lock:
                cancelled = self._cancelled(operation)
            if cancelled:
                self.backend.destroy_slot(target_slot, graceful_seconds=5)
                self.backend.refresh_account_firewall(list(self.backend.slot_controls(source_slot, require_both=False).values()))
                self._finish(operation, 'cancelled')
                return True

            # 2.5 入口暂存与不可逆提交前先令原编排停接新巡检/新写并实证静止（用户 API 零停顿）：
            # 若在途后台巡检（如 20s 远端额度 SSH）或预热窗口内新进入的长任务/node_image_fetch 未能在窗口内收口，
            # 切前干净回退并恢复蓝组编排，绝不在不可逆切流后超时落入 reconcile。
            blue_orch_drained = True
            self.backend.slot_request(
                source_slot, 'orchestrator', '/internal/slot-drain',
                {'drain_hold_ms': BLUE_ORCH_QUIESCE_HOLD_MS, 'persistent': False},
            )
            try:
                self._wait_source_orchestrator_quiesced(source_slot, timeout=BLUE_ORCH_QUIESCE_TIMEOUT_SECONDS)
            except RuntimeError as error:
                raise TimeoutError(f'原槽位编排在切流前未能收口（{error}），蓝组保持在线运行，请稍后重试') from error

            # 2.6 在原网关持续正常接流（零入口暂存）期间完成环境快照刷新、目标槽 serving 激活、健康验收与滚动计划落盘：
            # 先立刻续租原编排 15s 短租期并纳入 13.0s 预算，再采集新鲜环境快照并复核编排仍静止，
            # 杜绝 10s 静止等待 + 环境重读跨过 15s 租期空窗导致原编排恢复调度。
            self._phase(operation, 'verifying')
            orch_verify_started = time.monotonic()
            self.backend.slot_request(
                source_slot, 'orchestrator', '/internal/slot-drain',
                {'drain_hold_ms': BLUE_ORCH_QUIESCE_HOLD_MS, 'persistent': False},
            )
            refresh_envs = getattr(self.backend, 'refresh_bluegreen_environments', None)
            if callable(refresh_envs):
                fresh_environments = refresh_envs(operation)
                if isinstance(fresh_environments, list):
                    operation['before']['environments'] = fresh_environments
                    self._record(operation)
                try:
                    self._wait_source_orchestrator_quiesced(source_slot, timeout=1.0)
                except RuntimeError as error:
                    raise TimeoutError(f'刷新环境后复核原编排静止失败（{error}），原槽保持在线运行，请稍后重试') from error
            self.backend.slot_request(target_slot, 'gateway', '/internal/standby/activate-serving', {})
            self.backend.slot_request(target_slot, 'orchestrator', '/internal/standby/activate-serving', {})
            self.backend.verify_slot_health(target_slot, operation, selected, plan)
            operation['account_rollout'] = self.backend.stage_local_rollout(operation, selected)
            if time.monotonic() - orch_verify_started >= BLUE_ORCH_PRE_HOLD_VERIFY_BUDGET_SECONDS:
                raise TimeoutError('目标槽验收耗时超过原编排静止租期安全预算，蓝组保持在线运行，请稍后重试')

            # 3. 亚秒级有界暂存热切（仅含排空收紧、可选内核激活、提交落盘与 /_ingress/switch）：切前失败零副作用回退蓝组。
            operation['bluegreen']['phase'] = 'holding'
            hold_started = time.monotonic()
            holding = True
            self.backend.ingress_request('/_ingress/hold', {'hold_timeout_ms': DEFAULT_INGRESS_HOLD_MS})
            blue_gw_drained = True
            self.backend.slot_request(
                source_slot, 'gateway', '/admin/runtime/system-update/slot-drain',
                {'drain_hold_ms': DEFAULT_BLUE_DRAIN_HOLD_MS, 'persistent': False},
            )
            # 同步将原编排短租期收口至 4000ms（严格短于 5000ms hold），维持崩溃自愈先恢复蓝组再放行暂存的不变量；
            # 同时复核自 orch_verify_started 起的累计耗时未超 15s 原租期且回执确认零控制活动，杜绝空窗重新接活。
            orch_drain_reply = self.backend.slot_request(
                source_slot, 'orchestrator', '/internal/slot-drain',
                {'drain_hold_ms': DEFAULT_BLUE_DRAIN_HOLD_MS, 'persistent': False},
            )
            if time.monotonic() - orch_verify_started >= (BLUE_ORCH_QUIESCE_HOLD_MS / 1000.0):
                raise TimeoutError('原编排静止租期在进入暂存收紧前已到期，已自动回退蓝组，请稍后重试')
            if isinstance(orch_drain_reply, dict):
                raw_acts = orch_drain_reply.get('activities') if 'activities' in orch_drain_reply else ()
                non_stream_acts = (
                    [a for a in raw_acts if not (isinstance(a, str) and a.startswith('job:node-stream:'))]
                    if isinstance(raw_acts, (list, tuple)) else ['<invalid>']
                )
                if int(orch_drain_reply.get('control_active') or 0) > 0 or non_stream_acts:
                    raise TimeoutError('原编排在暂存收紧前出现新控制活动，已自动回退蓝组，请稍后重试')
            if time.monotonic() - hold_started >= BLUE_CUTOVER_PRE_COMMIT_BUDGET_SECONDS:
                raise TimeoutError('切流前校验耗时超过蓝组短租期安全预算，已自动回退蓝组，请稍后重试')
            if kernel and 'applied' not in kernel and not operation['account_rollout']:
                if self.backend.tui_kernel_rollout_blockers(kernel):
                    raise ValueError('仍有原 sender 运行，待停止或换版后重试系统更新')
                kernel_applied_here = True
                kernel['applied'] = self.backend.update_tui_kernel(kernel, 'apply')['selection']
            self._record(operation)

            # 不可逆提交点：在 _retention_change() 锁内先做最终预算复核（覆盖取锁与持久化抖动），
            # 确认未超蓝组 4000ms 短租期安全预算后再原子落盘 current 与 release_started=True。
            self._phase(operation, 'committing')
            with self._retention_change():
                if time.monotonic() - hold_started >= BLUE_CUTOVER_PRE_COMMIT_BUDGET_SECONDS:
                    raise TimeoutError('切流前校验耗时超过蓝组短租期安全预算，已自动回退蓝组，请稍后重试')
                selected['installed_at'] = utc_now()
                if operation.get('after'):
                    selected['data_versions'] = operation['after']
                self.state['history'] = [operation['original'], *[item for item in self.state['history']
                    if item['release']['release'] != selected['release']['release']]][:64]
                self.state['current'] = selected
                operation['previous_rollout'] = self.state.get('account_rollout_operation')
                self.state['account_rollout_operation'] = operation['operation_id']
                operation['release_started'] = True
                operation['bluegreen']['phase'] = 'switching'
                self._record(operation)
            self.backend.commit_bluegreen_env_and_upstream(candidate, source_slot=source_slot, target_slot=target_slot)
            # 先完成入口切流再升级蓝组为持久排空：若切流前进程崩溃，蓝组 4000ms 短租期会先于 5000ms hold 超时自愈，
            # 绝不会把暂存请求放回永久排空的蓝组造成持续 503。
            self.backend.ingress_request('/_ingress/switch', {'upstream': f'http://gateway-{target_slot}:5674'})
            holding = False
            self.backend.slot_request(
                source_slot, 'gateway', '/admin/runtime/system-update/slot-drain',
                {'drain_hold_ms': DEFAULT_BLUE_DRAIN_HOLD_MS, 'persistent': True},
            )
            self.backend.slot_request(
                source_slot, 'orchestrator', '/internal/slot-drain',
                {'drain_hold_ms': DEFAULT_BLUE_DRAIN_HOLD_MS, 'persistent': True},
            )

            # 4. 切流持久排空后二次实证原编排静止（通常首次探测即通过），再交接后台循环所有权给绿组。
            self._wait_source_orchestrator_quiesced(source_slot, timeout=BLUE_ORCH_QUIESCE_TIMEOUT_SECONDS)
            self.backend.slot_request(target_slot, 'gateway', '/internal/standby/activate-background', {})
            self.backend.slot_request(target_slot, 'orchestrator', '/internal/standby/activate-background', {})
            reopened = utc_now()
            with self._retention_change():
                previous_active = self.state.get('active_operation')
                previous_pending = self.state.get('pending_cleanup_operation')
                snapshot_op = copy.deepcopy(operation)
                snapshot_op['bluegreen']['phase'] = 'draining_old'
                snapshot_op.update(
                    phase='succeeded',
                    admission_reopened_at=reopened,
                    error=None,
                    completion_revision=self.state['revision'],
                    updated_at=reopened,
                )
                self.state['pending_cleanup_operation'] = operation['operation_id']
                self.state['active_operation'] = None
                try:
                    self._record(snapshot_op)
                except Exception:
                    self.state['active_operation'] = previous_active
                    self.state['pending_cleanup_operation'] = previous_pending
                    raise
                operation.clear()
                operation.update(snapshot_op)
            self._start_blue_drain(source_slot, target_slot)
            return True
        except Exception as error:
            reason = str(error) if isinstance(error, (ValueError, TimeoutError)) else '蓝绿切流失败，需要核对运行状态'
            if operation.get('release_started'):
                # 已跨过提交边界绝不回滚或恢复快照，仅置 reconcile 对账。
                try:
                    self._phase(operation, 'reconcile', error='蓝绿新槽已开放接流，后续状态待对账')
                except Exception:
                    operation['phase'] = 'reconcile'
                return True
            # 切前失败零副作用回退：先按已尝试角色幂等恢复蓝组接单 -> 再解除入口暂存（杜绝 503 窗口）-> 恢复切前激活内核 -> 销毁绿组 -> 收敛防火墙。
            if blue_gw_drained:
                try:
                    self.backend.slot_request(source_slot, 'gateway', '/admin/runtime/system-update/slot-resume', {})
                except Exception:
                    pass
            if blue_orch_drained:
                try:
                    self.backend.slot_request(source_slot, 'orchestrator', '/internal/slot-resume', {})
                except Exception:
                    pass
            if holding:
                try:
                    self.backend.ingress_request('/_ingress/abort-hold', {})
                except Exception:
                    pass
            if kernel_applied_here and kernel:
                try:
                    self.backend.update_tui_kernel(kernel, 'restore')
                    kernel.pop('applied', None)
                except Exception:
                    pass
            if standby_started:
                try:
                    self.backend.destroy_slot(target_slot, graceful_seconds=5)
                except Exception:
                    pass
            if firewall_expanded:
                try:
                    self.backend.refresh_account_firewall(list(self.backend.slot_controls(source_slot, require_both=False).values()))
                except Exception:
                    pass
            self._finish(operation, 'failed', error=reason[:300])
            return True

    def _execute(self, operation: dict, previous_operation: str | None = None) -> None:
        descriptor = None
        start_prefetch = False
        admission_released = False
        try:
            self._stop_active_prefetch()
            selected = operation['selected']
            folder = self.root / 'releases' / operation['target_release']
            self.cleanup_idle_images(operation['operation_id'], preferred=previous_operation, include_pending=False)
            prepared_images = None
            if operation['request'].get('prepared_operation_id'):
                self.backend.verify_prepared(operation['target'], selected['selection'], folder,
                    prepared_images=operation.get('prepared_images'))
            else:
                reported = {}
                emitted_progress = {}
                component_labels = {'control': '平台与网关镜像', 'account': '账号运行镜像', 'bundle': '离线镜像包'}

                def report(value):
                    now = time.monotonic()
                    unit = (value['source'], value['component'])
                    at, state = reported.get(unit, (0.0, None))
                    if state == value['state'] and now - at < 0.5:
                        return
                    self._phase(operation, 'preparing', download_progress=value)
                    reported[unit] = (now, value['state'])
                    label = component_labels.get(value['component'], value['component'])
                    downloaded = value.get('downloaded_bytes')
                    total = value.get('total_bytes')
                    speed = value.get('bytes_per_second')
                    percent = (int(downloaded * 100 // total)
                        if isinstance(downloaded, int) and isinstance(total, int) and total > 0 and 0 <= downloaded <= total
                        else None)
                    bucket = (percent // 10) * 10 if percent is not None else None
                    prev_state, prev_bucket = emitted_progress.get(unit, (None, None))
                    if value['state'] != prev_state or (value['state'] == 'downloading' and bucket is not None and bucket != prev_bucket):
                        emitted_progress[unit] = (value['state'], bucket)
                        if value['state'] == 'cached':
                            self.emit_event('download', 'info', f'{label}命中本地缓存', operation_id=operation['operation_id'])
                        elif value['state'] == 'loading':
                            self.emit_event('download', 'info', f'{label}正在解包', operation_id=operation['operation_id'], progress_percent=percent)
                        elif value['state'] == 'verifying':
                            self.emit_event('download', 'info', f'{label}传输完成，正在校验', operation_id=operation['operation_id'])
                        elif value['state'] == 'downloading':
                            if isinstance(downloaded, int) and isinstance(total, int) and total > 0:
                                text = f'正在下载{label}：{_format_transfer_size(downloaded)} / {_format_transfer_size(total)} ({percent}%)'
                            elif isinstance(downloaded, int) and downloaded > 0:
                                text = f'正在下载{label}：已传输 {_format_transfer_size(downloaded)}'
                            else:
                                text = f'开始拉取{label}'
                            if isinstance(speed, int) and speed > 0:
                                text += f' · {_format_transfer_size(speed)}/s'
                            self.emit_event('download', 'info', text, operation_id=operation['operation_id'], progress_percent=percent)

                def record_image(role, entry, source, existed, image_id):
                    with self.lock:
                        record = image_record(role, entry, image_id)
                        operation.setdefault('image_acquisitions', {})[source + ':' + role] = {
                            'source': source, 'existed': existed, 'image': record}
                        self._record(operation)

                prepared_images = self.backend.prepare(operation['target'], selected['selection'], folder, report,
                    original_control=operation['original']['selection']['control'], record_image=record_image)
            if self._cancelled(operation):
                self._finish(operation, 'cancelled')
                return
            capability = getattr(self.backend, 'fast_transition', None)
            fast = bool(capability and capability(operation['original'], selected))
            supports_rollout = getattr(self.backend, 'supports_local_rollout', None)
            rolling = bool(operation['action'] != 'rollback' and supports_rollout
                and supports_rollout(operation['original'], selected))
            if operation['action'] == 'prepare':
                self.backend.prepare_switch(operation, selected)
                if self._cancelled(operation):
                    self._finish(operation, 'cancelled')
                    return
                operation['fast_transition'] = fast and rolling
                if prepared_images is not None:
                    operation['prepared_images'] = prepared_images
                prefetch_nodes = getattr(self.backend, 'prefetch_nodes', None)
                with self._retention_change():
                    if prefetch_nodes is not None:
                        self.state['active_prefetch_operation'] = operation['operation_id']
                        start_prefetch = True
                    self.state['active_operation'] = None
                    operation['completion_revision'] = self.state['revision']
                    self._phase(operation, 'prepared')
                return
            inherited_kernel = self._pending_tui_kernel(selected)
            operation['fast_transition'] = fast
            operation['rolling_accounts'] = rolling
            # 只切换中央服务可以保留旧账号，主动关闭推理仍由原能力单独决定。
            central_only = fast or rolling
            # 非快速切换（兼容安装/全量回退）在停服前仍同步完成远程节点材料预取，避免慢节点把拉取拖入停服窗口。
            prefetch_nodes = getattr(self.backend, 'prefetch_nodes', None)
            if not central_only and prefetch_nodes is not None:
                def emit_sync_node(step: str, level: str, message: str) -> None:
                    self.emit_event(step, level, message, operation_id=operation['operation_id'])

                try:
                    prefetch_nodes(operation, selected, lambda: self._record(operation),
                        lambda: self._cancelled(operation), emit=emit_sync_node, include_disabled=True)
                except TypeError as error:
                    if 'emit' not in str(error) and 'include_disabled' not in str(error):
                        raise
                    prefetch_nodes(operation, selected, lambda: self._record(operation), lambda: self._cancelled(operation))
                if self._cancelled(operation):
                    self._finish(operation, 'cancelled')
                    return
                # 兼容全停升级必须在 block() 之前确认全部受管节点材料（镜像与 CLI）均已就绪，任一失败或不可达直接中止零停服。
                for peer in (operation.get('cluster_nodes') or {}).get('nodes') or ():
                    prep = peer.get('preparation') or {}
                    if prep.get('reason') == '节点尚未安装原组件':
                        continue
                    if peer.get('phase') != 'prepared':
                        node_label = peer.get('name') or f"节点 {peer.get('node_id')}"
                        reason_text = prep.get('reason') or f"目标材料准备未完成（{peer.get('phase')}）"
                        raise ValueError(f'节点 {node_label} {reason_text}，已中止停机切换')
            descriptor = self._acquire_update_storage()
            capture_args = (operation['original'], True) if central_only else (operation['original'],)
            capture_options = {'control_only': True} if rolling else {}
            operation['before'] = self.backend.capture(*capture_args, **capture_options)
            self.backend.prepare_switch(operation, selected)
            if self._cancelled(operation):
                self._finish(operation, 'cancelled')
                return
            if self._try_execute_bluegreen(operation, selected, inherited_kernel):
                return
            self._phase(operation, 'draining')
            self.backend.block(operation)
            operation['admission_blocked_at'] = utc_now()
            self._record(operation)
            quick_drain = (fast or rolling) and not self._cancelled(operation) and self.backend.cancel_inference(operation) is not False
            timeout = FAST_CUTOVER_SETTLE_SECONDS if quick_drain else operation['request']['drain_timeout_seconds']
            deadline = time.monotonic() + timeout
            drain_attempts = 0
            while True:
                if self._cancelled(operation):
                    self.backend.abandon(operation)
                    self._finish(operation, 'cancelled', admission_reopened_at=utc_now())
                    return
                if (operation['before'].get('stopped_gate_nodes')
                        and not self.backend.freeze_stopped_nodes(operation, lambda: self._record(operation))):
                    evidence = {'ready': False, 'blockers': ['等待网关及原节点正在执行的工作收口']}
                else:
                    evidence = self.backend.drained(operation)
                if evidence['ready']:
                    break
                self._phase(operation, 'draining', blockers=evidence['blockers'])
                if time.monotonic() >= deadline:
                    raise TimeoutError('切换收尾超过时限' if quick_drain else '在途工作排空超时')
                drain_attempts += 1
                time.sleep(0.15 if drain_attempts <= 12 else 0.5)
            # 以在途自然结束后的身份和环境为切换基线，接纳原工作合法完成的变化。
            settled = self.backend.capture(*capture_args, **capture_options)
            if settled.get('stopped_gate_nodes', []) != operation['before'].get('stopped_gate_nodes', []):
                raise ValueError('切换前历史环境的参与节点已变化')
            operation['before'] = settled
            validate_settled = getattr(self.backend, 'validate_settled_switch', None)
            if validate_settled is not None:
                # 在排空静止后、进入节点准备/停控制面/数据库快照前复检目标能力，拦截排空窗口内新切的 1.6.1 账号。
                validate_settled(operation, selected)
            if (inherited_kernel and not operation['rolling_accounts']
                    and self.backend.tui_kernel_rollout_blockers(inherited_kernel)):
                # 全量切换无法续接旧角色的后台归属，先让原作业完成，避免丢失待激活选择。
                raise ValueError('上次账号更新仍有原 sender 运行，待原环境换版或停止后重试')
            prepare_nodes = getattr(self.backend, 'prepare_nodes', None)
            nodes = operation['before'].get('nodes', [])
            if central_only and nodes:
                operation['cluster_nodes'] = {'phase': 'background', 'nodes': [
                    {'node_id': row['id'], 'name': row['name'], 'phase': 'background', 'running': False} for row in nodes]}
                self._record(operation)
            elif prepare_nodes is not None and nodes:
                prepare_nodes(operation, selected, lambda: self._record(operation), lambda: self._cancelled(operation))
            # 与取消接口共用锁，使最后一次取消核对和进入切换成为同一个边界。
            with self.lock:
                cancelled = self._cancelled(operation)
                if not cancelled:
                    self._phase(operation, 'switching', blockers=[])
            if cancelled:
                self.backend.abandon(operation)
                self._finish(operation, 'cancelled', admission_reopened_at=utc_now())
                return
            if self.policy['schema_version'] == 2:
                self._phase(operation, 'snapshotting')
                self.backend.snapshot_databases(operation, selected, lambda: self._record(operation))
                if operation['target']['schema_version'] == 2:
                    assets = self._migration_assets(operation['target'])
                    self._phase(operation, 'migrating')
                    self.backend.migrate_databases(operation, assets['plan'], lambda: self._record(operation))
                self._phase(operation, 'switching')
            self.backend.switch(operation, selected)
            self._phase(operation, 'verifying')
            kernel = self.backend.plan_tui_kernel(operation) or inherited_kernel
            stage_thread = None
            stage_result: dict = {}
            if kernel:
                operation['tui_kernel'] = kernel
                self._record(operation)
                if operation['rolling_accounts']:
                    if not kernel.get('inherited'):
                        # 滚动模式下将内核入库与新控制服务冷启动探测重叠，减少 1~2s 停服时间；失败前必定汇合再回滚。
                        def run_kernel_stage() -> None:
                            try:
                                stage_result['selection'] = self.backend.update_tui_kernel(kernel, 'stage')['selection']
                            except BaseException as error:
                                stage_result['error'] = error

                        stage_thread = threading.Thread(target=run_kernel_stage, daemon=True, name='v3-tui-kernel-stage')
                        stage_thread.start()
                else:
                    kernel['applied'] = self.backend.update_tui_kernel(kernel, 'apply')['selection']
                    self._record(operation)
            control_deadline = time.monotonic() + CONTROL_HEALTH_TIMEOUT_SECONDS
            try:
                checks = self.backend.wait_controls(control_deadline, central_only, control_only=rolling)
            finally:
                if stage_thread is not None:
                    stage_thread.join(timeout=125)
            if isinstance(checks, dict):
                operation.setdefault('control_health', {})['candidate'] = checks
                self._record(operation)
            if stage_thread is not None:
                if stage_thread.is_alive():
                    raise TimeoutError('中央 V2 内核入库超时，请核对更新状态')
                if 'error' in stage_result:
                    raise stage_result['error']
                kernel['staged'] = stage_result['selection']
                self._record(operation)
            resume_nodes = getattr(self.backend, 'resume_nodes', None)
            if not central_only and resume_nodes is not None and nodes:
                operation['node_resume_started'] = True
                self._record(operation)
                resume_nodes(operation, selected, lambda: self._record(operation))
            if operation['rolling_accounts']:
                operation['account_rollout'] = self.backend.stage_local_rollout(operation, selected)
                if kernel and 'applied' not in kernel and not operation['account_rollout']:
                    # 空的账号计划可能缺少尚未登记的原 sender，仍需核对物理退场。
                    if self.backend.tui_kernel_rollout_blockers(kernel):
                        raise ValueError('仍有原 sender 运行，待停止或换版后重试系统更新')
                    kernel['applied'] = self.backend.update_tui_kernel(kernel, 'apply')['selection']
                self._record(operation)
            else:
                self.backend.update_environments(operation, selected, lambda: self._record(operation))
                if (operation.get('action') == 'install'
                        and any((n.get('preparation') or {}).get('release') != selected['selection']['control']['release']
                                for n in operation['before'].get('nodes', []))
                        and hasattr(self.backend, 'stage_local_rollout')):
                    self.backend.stage_local_rollout(operation, selected)
            self.backend.health(operation, selected)
            self._phase(operation, 'committing')
            with self._retention_change():
                selected['installed_at'] = utc_now()
                if operation.get('after'):
                    selected['data_versions'] = operation['after']
                self.state['history'] = [operation['original'], *[item for item in self.state['history']
                    if item['release']['release'] != selected['release']['release']]][:64]
                self.state['current'] = selected
                operation['previous_rollout'] = self.state.get('account_rollout_operation')
                self.state['account_rollout_operation'] = operation['operation_id'] if operation['rolling_accounts'] else None
                self._record(operation)
            operation['release_started'] = True
            self._record(operation)
            self.backend.release(operation)
            admission_released = True
            reopened = utc_now()
            # 恢复接单后立即宣告 succeeded，避免完整快照校验与旧镜像回收拖慢用户体感；持久登记待回收 ID 交由后台异步完成。
            # 写盘异常时保持 active_operation 与原阶段，绝不落入 restore() 回滚已对外开放接单的新版本。
            with self._retention_change():
                previous_active = self.state.get('active_operation')
                previous_pending = self.state.get('pending_cleanup_operation')
                snapshot_op = copy.deepcopy(operation)
                snapshot_op.update(phase='succeeded', admission_reopened_at=reopened,
                    error=None, completion_revision=self.state['revision'], updated_at=reopened)
                self.state['pending_cleanup_operation'] = operation['operation_id']
                self.state['active_operation'] = None
                try:
                    self._record(snapshot_op)
                except Exception:
                    self.state['active_operation'] = previous_active
                    self.state['pending_cleanup_operation'] = previous_pending
                    raise
                operation.clear()
                operation.update(snapshot_op)
        except Exception as error:
            phase = operation['phase']
            if isinstance(error, ControlHealthTimeout):
                operation.setdefault('control_health', {})['candidate'] = error.probes
            reason = str(error) if isinstance(error, (ValueError, TimeoutError)) else '更新执行失败，需要核对运行状态'
            if isinstance(error, ControlHealthTimeout):
                reason = '候选' + reason
            reason = reason[:300]
            if admission_released:
                # 门禁已开放，绝不能执行版本回滚；保留 active_operation 供对账或恢复续办已提交的新版本。
                try:
                    self._phase(operation, 'reconcile', error='新版本已开放接单，终态记录保存失败需要对账')
                except Exception:
                    operation['phase'] = 'reconcile'
            elif phase == 'preparing':
                self._finish(operation, 'failed', error=reason)
            elif phase == 'draining':
                try:
                    self.backend.abandon(operation)
                    self._finish(operation, 'failed', error=reason, admission_reopened_at=utc_now())
                except Exception:
                    self._phase(operation, 'reconcile', error='排空失败，维护门禁及原版状态需要对账')
            elif phase == 'cleaning':
                self._finish(operation, 'succeeded_cleanup_pending', error='新版本已生效，旧制品回收需要重试')
            elif (phase == 'committing' and operation.get('release_started')
                    and (operation.get('rolling_accounts') or operation.get('stopped_gate_intents'))):
                self._phase(operation, 'reconcile', error='新版本开放准入结果待核对')
            else:
                try:
                    self._phase(operation, 'restoring', error=reason)
                    self.backend.restore(operation, lambda: self._record(operation))
                    with self._retention_change():
                        self.state['current'] = operation['original']
                        if 'previous_rollout' in operation:
                            self.state['account_rollout_operation'] = operation['previous_rollout']
                        self.state['history'] = [item for item in self.state['history'] if item['release']['release'] != operation['original']['release']['release']]
                    self._finish(operation, 'restored', error=reason, admission_reopened_at=utc_now())
                except Exception:
                    self._phase(operation, 'reconcile', error='切换恢复尚未完成，维护门禁保持关闭')
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if start_prefetch:
                self._start_background_prefetch(operation['operation_id'], selected)
            if operation['phase'] in ('cancelled', 'failed', 'restored', 'prepared'):
                self.cleanup_idle_images(preferred=operation['operation_id'], include_pending=False)
            elif operation['phase'] == 'succeeded':
                self._start_post_install_cleanup()
            self._start_rollout()

    def _acquire_update_storage(self) -> int:
        # 等待同进程已开始的回收。对于备份或外部维护，仍沿用原存储锁的非阻塞合同。
        with self.idle_image_cleanup:
            return acquire_storage_lock(Path(self.policy['data_root']))

    @contextmanager
    def _retention_change(self):
        # 先拿跨进程锁再拿状态锁，持共享锁的编排端可回读私有保护集。
        with image_retention_lock(self.bench, exclusive=True, create=True), self.lock:
            yield

    def _image_protections(self) -> tuple[list[dict], set[str]]:
        with self.lock:
            installations = [(item, {}) for item in [self.state['current'], *self.state['history'][:2]]]
            ignored = set()
            active = self.state.get('active_operation')
            if active:
                ignored.add(active)
                operation = self._operation(active)
                installations += [(operation['original'], {}), (operation['selected'], operation.get('prepared_images') or {}),
                    ({'selection': {role: operation['target'][role] for role in ROLES}}, {})]
            last = self.state.get('last_operation')
            prepared = self._operation(last) if last else None
            if self._prepared_candidate(prepared) is not None:
                ignored.add(last)
                installations.append((prepared['selected'], prepared.get('prepared_images') or {}))
            prefetch_id = self.state.get('active_prefetch_operation')
            if prefetch_id and prefetch_id not in ignored:
                ignored.add(prefetch_id)
                try:
                    prefetch_op = self._operation(prefetch_id)
                    installations.append((prefetch_op['selected'], prefetch_op.get('prepared_images') or {}))
                except (OSError, ValueError, KeyError):
                    pass
            rollout = self._current_rollout()
            if rollout is not None:
                installations += [(rollout['original'], {}), (rollout['selected'], {})]
            entries = [image_record(role, entry, ids.get(role))
                for installation, ids in installations for role, entry in installation['selection'].items()]
            return entries, ignored

    def _operation_ids(self, after: str = '') -> list[str]:
        try:
            parent = directory_fd(self.root / 'operations')
        except FileNotFoundError:
            return []
        try:
            with os.scandir(parent) as entries:
                return sorted(item.name for item in entries
                    if item.name > after and canonical_uuid(item.name) and item.is_dir(follow_symlinks=False))
        finally:
            os.close(parent)

    def _signed_artifacts(self, identifier: str) -> tuple[dict, dict, dict] | None:
        operation = self._operation(identifier)
        if operation['phase'] not in DONE:
            return None
        request = validate_operation(operation['request'])
        if (operation['operation_id'] != identifier or request['operation_id'] != identifier
                or operation['schema_version'] != 1 or operation['action'] not in ('prepare', 'install', 'rollback')
                or request['target_release'] != operation['target_release'] or not canonical_uuid(operation['epoch'])):
            raise ValueError('镜像回收操作归属无效')
        target = self.load_release(request['target_release'], request['target_manifest_sha256'])
        selection = operation['selected']['selection']
        if (operation['target'] != target or operation['selected']['release'] != target or set(selection) != set(ROLES)):
            raise ValueError('镜像回收记录与签名发行不一致')
        for role, entry in selection.items():
            source = self.load_release('system-' + entry['release'])
            if entry != source[role]:
                raise ValueError('镜像回收组件的签名来源已变化')
        return operation, target, selection

    def _acquired_images(self, identifier: str, operation: dict, target: dict, selection: dict):
        saved = operation.get('image_acquisitions')
        if saved is not None:
            for value in saved.values():
                if value['existed'] is not False or value['source'] not in ('bundle', 'registry'):
                    continue
                claimed = value['image']
                role = claimed['role']
                source = target if value['source'] == 'bundle' else selection
                actual = image_record(role, source[role], claimed.get('image_id'))
                if claimed == actual:
                    yield {**actual, 'operation_id': identifier, 'write_pending': actual['image_id'] is None}
            return
        # 旧版提交操作先落盘，随后才写入 Docker。旧终态的已签名选择仍是合法的准备意图。
        for role in ROLES:
            saved_id = (operation.get('prepared_images') or {}).get(role)
            yield {**image_record(role, selection[role], saved_id), 'operation_id': identifier}
        if (operation.get('download_progress') or {}).get('source') == 'bundle':
            for role in ROLES:
                if target[role] != selection[role]:
                    yield {**image_record(role, target[role]), 'operation_id': identifier}

    def _image_cleanup_receipt(self, identifier: str) -> dict:
        path = self.root / 'operations' / identifier / 'image-cleanup.json'
        try:
            recorded = strict_json(safe_read(path, STATE_LIMIT, private=True), STATE_LIMIT)
            if recorded['operation_id'] == identifier:
                return recorded
        except FileNotFoundError:
            pass
        return {'operation_id': identifier, 'references': []}

    def _retired_host_images(self, preferred: str | None, *, respect_cooldown: bool = False) -> list[dict]:
        protections, ignored = self._image_protections()
        protected = protection_keys(protections)
        page = self._operation_ids(self.image_cleanup_cursor)[:PAGE_SIZE + 1]
        self.image_cleanup_cursor = page[PAGE_SIZE - 1] if len(page) > PAGE_SIZE else ''
        now = time.monotonic()
        self.image_retry_after = {ref: until for ref, until in self.image_retry_after.items() if until > now}
        result = []
        for identifier in dict.fromkeys((preferred, *page[:PAGE_SIZE])):
            if identifier is None or identifier in ignored:
                continue
            try:
                checked = self._signed_artifacts(identifier)
                if checked is None:
                    continue
                done = set(self._image_cleanup_receipt(identifier)['references'])
                for candidate in self._acquired_images(identifier, *checked):
                    reference = candidate['reference']
                    if (reference not in done and not (respect_cooldown and reference in self.image_retry_after)
                            and not protection_keys([candidate]) & protected):
                        result.append(candidate)
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
                _LOG.debug('历史镜像记录延期核对 operation=%s error_type=%s', identifier, type(error).__name__)
        return result

    @contextmanager
    def _live_image_protection(self):
        with image_retention_lock(self.bench, exclusive=False):
            check = getattr(self.backend, 'check_image_cleanup', None)
            if check is not None:
                check()
            yield protection_keys(self._image_protections()[0])

    def _cleanup_images(self, candidates: list[dict], *, prune_history: bool) -> dict:
        with self.lock:
            current, history = self.state['current'], self.state['history']
        result = self.backend.cleanup(current, history, [], candidates=candidates,
            live_protection=self._live_image_protection, prune_history=prune_history)
        self._record_image_cleanup(candidates, result)
        return result

    def _record_image_cleanup(self, candidates: list[dict], result: dict) -> None:
        removed, absent, retained = (set(result.get(key, ())) for key in ('removed', 'absent', 'retained'))
        processed = removed | absent | retained
        by_operation = {}
        for item in candidates:
            identifier, reference = item['operation_id'], item['reference']
            if reference in processed:
                flags = by_operation.setdefault(identifier, {})
                flags[reference] = flags.get(reference, False) or item.get('write_pending', False)
        now, monotonic = time.time(), time.monotonic()
        for identifier, flags in by_operation.items():
            recorded = self._image_cleanup_receipt(identifier)
            references = set(recorded['references'])
            absent_since = dict(recorded.get('absent_since') or {})
            for reference, pending in flags.items():
                if reference in retained and reference not in removed | absent:
                    self.image_retry_after[reference] = monotonic + IMAGE_RETAINED_RETRY_SECONDS
                    absent_since.pop(reference, None)
                    continue
                # 未确认的 Docker 写入可能在调用中断后完成。宽限后再次缺席才收口。
                if reference in absent and reference not in removed and pending:
                    remaining = image_write_grace(absent_since, reference, now)
                    if remaining:
                        self.image_retry_after[reference] = monotonic + min(IMAGE_WRITE_RETRY_SECONDS, remaining)
                        continue
                references.add(reference)
                absent_since.pop(reference, None)
                self.image_retry_after.pop(reference, None)
            updated = {**recorded, 'references': sorted(references)}
            if absent_since or 'absent_since' in recorded:
                updated['absent_since'] = absent_since
            if updated != recorded:
                atomic_json(self.root / 'operations' / identifier / 'image-cleanup.json', updated)

    def _start_post_install_cleanup(self) -> None:
        """恢复接单后在后台线程异步执行完整旧镜像与快照轮换，不阻塞用户看到成功终态。"""
        with self.lock:
            if not self.state.get('pending_cleanup_operation'):
                return
            if self.cleanup_worker and self.cleanup_worker.is_alive():
                return

            def run() -> None:
                try:
                    self.cleanup_idle_images(include_pending=True)
                finally:
                    with self.lock:
                        if self.cleanup_worker is threading.current_thread():
                            self.cleanup_worker = None

            self.cleanup_worker = threading.Thread(target=run, daemon=True, name='v3-post-install-cleanup')
            self.cleanup_worker.start()

    def cleanup_idle_images(self, operation_id: str | None = None, *, preferred: str | None = None,
                            include_pending: bool = True) -> None:
        """在空闲门禁内收口废弃候选及待完成的历史镜像/快照轮换，无回收需求时零存储锁。
        @param operation_id 自身处于准备前的原操作。@param preferred 优先核对刚失效的原操作。
        @param include_pending 是否一并处理安装成功后的待执行完整轮换。@return 无。
        """
        if not self.idle_image_cleanup.acquire(blocking=False):
            return
        descriptor = None
        try:
            with self.lock:
                active = self.state.get('active_operation')
                if active and (active != operation_id or self._operation(active)['phase'] != 'preparing'):
                    return
                pending_id = self.state.get('pending_cleanup_operation') if include_pending and operation_id is None and not active else None
            cursor = self.image_cleanup_cursor
            candidates = self._retired_host_images(preferred,
                respect_cooldown=operation_id is None and preferred is None and pending_id is None)
            if not candidates and not pending_id:
                return
            try:
                descriptor = acquire_storage_lock(Path(self.policy['data_root']))
            except (OSError, ValueError):
                self.image_cleanup_cursor = cursor
                raise
            if pending_id:
                result = self._cleanup_images(candidates, prune_history=True)
                if self.policy['schema_version'] == 2:
                    result['database_snapshots'] = self.backend.cleanup_database_snapshots({pending_id})
                # 在锁内重读最新 operation.json 仅合并 cleanup 字段，绝不覆盖并发进行的账号滚动或内核激活状态。
                self._merge_operation_fields(pending_id, {'cleanup': result})
                with self._retention_change():
                    if self.state.get('pending_cleanup_operation') == pending_id:
                        self.state['pending_cleanup_operation'] = None
                        self._persist()
                self.emit_event('cleaning', 'info', '后台旧镜像与历史快照回收完成', operation_id=pending_id)
                if result.get('removed'):
                    _LOG.info('已异步回收旧更新镜像 references=%s', result['removed'])
            else:
                result = self._cleanup_images(candidates, prune_history=False)
                if result.get('removed'):
                    _LOG.info('已回收废弃更新镜像 references=%s', result['removed'])
        except Exception as error:
            _LOG.debug('宿主候选镜像延期回收 error_type=%s', type(error).__name__)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            self.idle_image_cleanup.release()

    def _node_artifacts(self, identifier: str, body: dict, operation: dict, selection: dict) -> list[dict]:
        if not operation.get('node_prefetch_image'):
            return []
        directory = self.root / 'operations' / identifier / 'prefetch-records' / body['node_key']
        candidates = []
        for role in ROLES:
            try:
                record = strict_json(safe_read(directory / (role + '.json'), private=True))
            except FileNotFoundError:
                continue
            expected = {'operation_id': identifier, 'epoch': operation['epoch'], 'deployment': body['deployment'],
                'node_id': body['node_id'], 'node_key': body['node_key'], 'config_sha256': body['config_sha256']}
            if (any(record.get(key) != value for key, value in expected.items())
                    or type(record.get('node_revision')) is not int or record['existed'] is not False):
                continue
            image = image_record(role, selection[role], record['image'].get('image_id'))
            if image == record['image']:
                candidates.append({**image, 'operation_id': identifier, 'write_pending': image['image_id'] is None})
        if operation.get('node_prefetch_records') is True or directory.exists() or directory.is_symlink():
            return candidates
        # 已发布的旧 helper 无角色文件，仅复用已写到原操作的同节点结果。
        for peer in (operation.get('cluster_nodes') or {}).get('nodes', ()):
            if (peer.get('node_id') != body['node_id'] or peer.get('node_key') != body['node_key']
                    or peer.get('revision') != body['node_revision'] or peer.get('phase') != 'prepared'):
                continue
            for role, image_id in (peer.get('images') or {}).items():
                candidates.append({**image_record(role, selection[role], image_id), 'operation_id': identifier})
        return candidates

    def node_image_retention(self, body: dict) -> dict:
        """通过固定鉴权 UDS 提供 SSH 节点的保护集及已失效来源。
        @param body 原部署、节点配置及分页游标。@return 有界的私有保留视图。
        """
        if (set(body) != {'deployment', 'node_id', 'node_key', 'node_revision', 'config_sha256', 'after', 'protection_only'}
                or body['deployment'] != self.policy['deployment']
                or any(type(body[key]) is not int or body[key] <= 0 for key in ('node_id', 'node_revision'))
                or not isinstance(body['node_key'], str) or not NODE_KEY.fullmatch(body['node_key'])
                or not isinstance(body['config_sha256'], str) or not CONFIG_SHA.fullmatch(body['config_sha256'])
                or body['after'] is not None and not canonical_uuid(body['after'])
                or type(body['protection_only']) is not bool):
            raise ValueError('节点镜像保留查询范围无效')
        with self.lock:
            protected, ignored = self._image_protections()
            revision = self.state['revision']
        result = {'protocol': 1, 'deployment': body['deployment'], 'node_key': body['node_key'],
            'revision': revision, 'protected': protected, 'candidates': [], 'next': None}
        if body['protection_only']:
            return result
        page = self._operation_ids(body['after'] or '')[:PAGE_SIZE + 1]
        if len(page) > PAGE_SIZE:
            result['next'] = page[PAGE_SIZE - 1]
        for identifier in page[:PAGE_SIZE]:
            if identifier in ignored:
                continue
            try:
                checked = self._signed_artifacts(identifier)
                if checked is not None:
                    operation, _, selection = checked
                    result['candidates'].extend(self._node_artifacts(identifier, body, operation, selection))
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
                _LOG.debug('节点历史镜像延期核对 operation=%s error_type=%s', identifier, type(error).__name__)
        return result

    def complete_remote_node_rollout(self, body: dict) -> dict:
        """由中央编排经 updater.sock 报送远端节点滚动完成回执，在引擎锁内原子移除 remote_nodes 项。
        @param body 包含 deployment、node_key 与 control_release 的回执体。
        @return 移除摘要。
        """
        with self.lock:
            return self.backend.complete_remote_node_rollout(body)

    def _clean(self, operation: dict) -> None:
        try:
            result = self._cleanup_images(self._retired_host_images(None), prune_history=True)
            if self.policy['schema_version'] == 2:
                result['database_snapshots'] = self.backend.cleanup_database_snapshots({operation['operation_id']})
            self._finish(operation, 'succeeded', cleanup=result, error=None)
        except Exception:
            self._finish(operation, 'succeeded_cleanup_pending', error='服务已验收，旧制品回收需要重试')

    def control(self, identifier: str, action: str, body: dict) -> dict:
        """基于当前 revision 取消等待或恢复原操作。

        :param identifier: 原操作。
        :param action: cancel 或 recover。
        :param body: 仅含 expected_revision。
        :return: 已登记的操作状态。
        """
        if set(body) != {'expected_revision'} or action not in ('cancel', 'recover'):
            raise ValueError('更新控制参数无效')
        change = self._retention_change() if action == 'recover' else self.lock
        with change:
            if body['expected_revision'] != self.state['revision']:
                raise UpdateConflict('平台现场版本已经变化')
            operation = self._operation(identifier)
            if action == 'cancel':
                if operation['phase'] not in ('preparing', 'draining') or self.state.get('active_operation') != identifier:
                    raise UpdateConflict('操作已经进入切换或结束阶段')
                operation['cancel_requested'] = True
                self._record(operation)
            else:
                if self.worker and self.worker.is_alive():
                    raise UpdateConflict('原更新动作仍在收口')
                if self.state.get('active_operation') not in (None, identifier):
                    raise UpdateConflict('其他操作仍持有部署恢复权')
                stalled_commit = (operation['phase'] == 'committing'
                    and self.state.get('active_operation') == identifier
                    and operation.get('release_started') is True)
                if operation['phase'] not in ('reconcile', 'succeeded_cleanup_pending') and not stalled_commit:
                    raise UpdateConflict('本操作无需恢复')
                previous_prefetch = self.state.get('active_prefetch_operation')
                if previous_prefetch:
                    self._merge_operation_fields(previous_prefetch, {'node_prefetch_cancelled': True})
                self.state.update(active_operation=identifier, last_operation=identifier, revision=str(uuid.uuid4()))
                self._record(operation)
                self.worker = threading.Thread(target=self._recover, args=(operation,), daemon=True, name='v3-system-recover')
                self.worker.start()
            return self._public_operation(operation)

    def _recover(self, operation: dict) -> None:
        descriptor = None
        try:
            self._stop_active_prefetch()
            descriptor = self._acquire_update_storage()
            if operation.get('node_prefetch_image'):
                self.backend.cancel_node_prefetch(operation, lambda: self._record(operation))
            if operation['phase'] in ('cleaning', 'succeeded_cleanup_pending'):
                self._phase(operation, 'cleaning', admission_reopened_at=operation.get('admission_reopened_at') or utc_now())
                self._clean(operation)
                if operation['phase'] == 'succeeded':
                    with self._retention_change():
                        if self.state.get('pending_cleanup_operation') == operation['operation_id']:
                            self.state['pending_cleanup_operation'] = None
                            self._persist()
                return
            self.load_release(operation['original']['release']['release'])
            self.load_release(operation['target_release'], operation['request']['target_manifest_sha256'])
            if operation.get('bluegreen'):
                bg = operation['bluegreen']
                source_slot = bg.get('source_slot')
                target_slot = bg.get('target_slot')
                if operation.get('release_started') is True:
                    # 蓝绿已跨过不可逆提交点：沿持久槽位记录做幂等前向收口（绝不回滚或调离线门禁），
                    # 同时幂等补齐 state.current / history / account_rollout_operation，修复双写间隔崩溃失同步。
                    reconcile_fn = getattr(self.backend, 'reconcile_bluegreen_commit', None)
                    if not callable(reconcile_fn):
                        raise RuntimeError('当前后端不支持蓝绿前向对账')
                    source_slot, target_slot = reconcile_fn(operation, operation['selected'])
                    reopened = operation.get('admission_reopened_at') or utc_now()
                    with self._retention_change():
                        snapshot_op = self._reconcile_committed_bluegreen_state(operation, reopened)
                        snapshot_op['bluegreen']['phase'] = 'draining_old'
                        snapshot_op.update(
                            phase='succeeded',
                            admission_reopened_at=reopened,
                            error=None,
                            completion_revision=self.state['revision'],
                            updated_at=reopened,
                        )
                        self.state['pending_cleanup_operation'] = operation['operation_id']
                        self.state['active_operation'] = None
                        self._record(snapshot_op)
                        operation.clear()
                        operation.update(snapshot_op)
                    self._start_blue_drain(source_slot, target_slot)
                    self._start_post_install_cleanup()
                    return
                # 蓝绿切前中断：先严格确认可能遗留的在线迁移/预演容器收口并删预演目录（失败留 reconcile 不静默放行），
                # 再销毁待机槽、恢复原槽接单与收敛防火墙，严禁覆写真库或调用离线快照恢复。
                cleanup_fn = getattr(self.backend, 'cleanup_online_migration_artifacts', None)
                if callable(cleanup_fn):
                    cleanup_fn(operation, include_backup=False)
                if target_slot in ('blue', 'green'):
                    try:
                        self.backend.destroy_slot(target_slot, graceful_seconds=5)
                    except Exception:
                        pass
                if source_slot in ('blue', 'green'):
                    for role, path in (
                        ('gateway', '/admin/runtime/system-update/slot-resume'),
                        ('orchestrator', '/internal/slot-resume'),
                    ):
                        try:
                            self.backend.slot_request(source_slot, role, path, {})
                        except Exception:
                            pass
                    try:
                        self.backend.refresh_account_firewall(
                            list(self.backend.slot_controls(source_slot, require_both=False).values())
                        )
                    except Exception:
                        pass
                try:
                    self.backend.ingress_request('/_ingress/abort-hold', {})
                except Exception:
                    pass
                with self._retention_change():
                    if self.state['current'] != operation['original']:
                        self.state['current'] = operation['original']
                    if 'previous_rollout' in operation:
                        self.state['account_rollout_operation'] = operation['previous_rollout']
                    self.state['history'] = [
                        item for item in self.state['history']
                        if item['release']['release'] != operation['original']['release']['release']
                    ]
                self._finish(operation, 'failed', error='蓝绿切换前中断，原控制槽已保持在线')
                return
            folder = self.root / 'operations' / operation['operation_id']
            if 'before' not in operation:
                self._finish(operation, 'failed', error='执行在准备阶段中断')
                return
            if operation['phase'] == 'committing' and self.state['current']['release']['release'] == operation['target_release']:
                operation['release_started'] = True
                self._record(operation)
            committing = operation['phase'] == 'committing'
            releasing = operation['phase'] == 'reconcile' and operation.get('release_started') is True
            if (committing or releasing) and self.state['current']['release']['release'] == operation['target_release']:
                if self.backend.committed(operation):
                    self._phase(operation, 'cleaning', admission_reopened_at=operation.get('admission_reopened_at') or utc_now())
                    self._clean(operation)
                    return
                if operation.get('rolling_accounts') or operation.get('stopped_gate_intents'):
                    raise ValueError('新版本已提交，实际控制组件或门禁需要对账')
            self.backend.block(operation)
            if (folder / 'before.env').exists():
                self._phase(operation, 'restoring')
                self.backend.restore(operation, lambda: self._record(operation))
                with self._retention_change():
                    self.state['current'] = operation['original']
                    if 'previous_rollout' in operation:
                        self.state['account_rollout_operation'] = operation['previous_rollout']
                    self.state['history'] = [item for item in self.state['history'] if item['release']['release'] != operation['original']['release']['release']]
                self._finish(operation, 'restored', error='已按实际部署恢复原版本', admission_reopened_at=utc_now())
            elif 'before' in operation:
                self.backend.abandon(operation)
                self._finish(operation, 'failed', error='执行在切换前中断，原版本保持', admission_reopened_at=utc_now())
        except Exception:
            self._phase(operation, 'reconcile', error='更新恢复证据仍不完整，需要继续对账')
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if operation['phase'] in ('cancelled', 'failed', 'restored'):
                self.cleanup_idle_images(preferred=operation['operation_id'], include_pending=False)
            self._start_rollout()

    def resume(self) -> None:
        """重启后依持久阶段续接恢复，同时收口重启前遗留的后台预取和待完成清理。

        :return: None。
        """
        # 宿主重启前若存在后台远程节点预取，先收口孤儿容器并清空持久归属；清理失败则保留归属待后续复查。
        try:
            self._stop_active_prefetch()
        except Exception as error:
            _LOG.warning('启动清理遗留节点预取容器失败，已保留归属待复查 error_type=%s', type(error).__name__)
        start_cleanup = False
        with self._retention_change():
            identifier = self.state.get('active_operation')
            if not identifier:
                start_cleanup = bool(self.state.get('pending_cleanup_operation'))
                self._start_rollout()
            else:
                operation = self._operation(identifier)
                if operation['phase'] in DONE:
                    if (operation['phase'] == 'succeeded'
                            and operation.get('bluegreen')
                            and operation.get('release_started') is True):
                        # P1-07：若前向恢复在写入 operation.json(succeeded) 与 state.json 之间再次中断，
                        # 必须在释放 active_operation 前幂等补齐 current/history/account_rollout_operation。
                        reopened = operation.get('admission_reopened_at') or utc_now()
                        self._reconcile_committed_bluegreen_state(operation, reopened)
                        if not self.state.get('pending_cleanup_operation'):
                            self.state['pending_cleanup_operation'] = identifier
                    self.state['active_operation'] = None
                    self._persist()
                    start_cleanup = bool(self.state.get('pending_cleanup_operation'))
                    self._start_rollout()
                else:
                    self.worker = threading.Thread(target=self._recover, args=(operation,), daemon=True, name='v3-update-startup-recovery')
                    self.worker.start()
        if start_cleanup:
            self._start_post_install_cleanup()
        # 仅当不存在未完成恢复操作时才启动旧槽排空线程；若存在 active_operation，
        # 由 _recover 独占前向恢复并在确认入口切流后再启动旧槽排空，避免竞态误删仍承接流量的旧槽。
        has_active_recovery = False
        with self.lock:
            has_active_recovery = bool(self.state.get('active_operation'))
        gate_dir = self.root / 'gate'
        if not has_active_recovery and gate_dir.is_dir():
            try:
                upstream = read_ingress_upstream(gate_dir)
            except (OSError, ValueError):
                upstream = None
            if upstream and upstream.get('draining_slot'):
                self._start_blue_drain(upstream['draining_slot'], upstream['active_slot'])


class UpdateHTTPHandler(BaseHTTPRequestHandler):
    """仅在私有 Unix socket 上提供有界管理协议。"""

    def log_message(self, format, *args) -> None:
        """禁止默认日志打印内部 HTTP 内容。

        :param format: 原日志格式。
        :param args: 原参数。
        :return: None。
        """

    def _authenticated(self) -> bool:
        server = self.server
        credentials = self.connection.getsockopt(SOL_SOCKET, SO_PEERCRED, struct.calcsize('3i'))
        _, uid, _ = struct.unpack('3i', credentials)
        return uid == os.geteuid() and secrets.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + server.token)

    def _stream_events(self) -> None:
        """通过私有 UDS 推送有界脱敏 SSE 实时进度事件，支持 Last-Event-ID 与 after 续传。"""
        if not self._authenticated():
            self._reply(403, {'detail': '更新服务证明无效'})
            return
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=False)
        cursor_raw = self.headers.get('Last-Event-ID') or (query.get('after', [''])[0])
        after_id = 0
        if cursor_raw:
            if not re.fullmatch(r'\d{1,12}', cursor_raw.strip()):
                self._reply(400, {'detail': '事件游标无效'})
                return
            after_id = int(cursor_raw.strip())
        engine = self.server.engine
        after_id = engine.normalize_event_cursor(after_id)
        if not engine.acquire_sse_slot():
            self._reply(429, {'detail': '实时事件订阅连接已达上限'})
            return
        try:
            self.connection.settimeout(SSE_KEEPALIVE_SECONDS + 5.0)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('X-V3-Event-Stream-Id', engine._event_stream_id)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(b': connected\n\n')
            self.wfile.flush()
            last_ping = time.monotonic()
            while True:
                items = engine.wait_events(after_id, timeout=1.0)
                if items:
                    for item in items:
                        payload = json.dumps(item, ensure_ascii=False, separators=(',', ':'))
                        chunk = f"id: {item['id']}\nevent: update\ndata: {payload}\n\n".encode('utf-8')
                        self.wfile.write(chunk)
                        after_id = item['id']
                    self.wfile.flush()
                    last_ping = time.monotonic()
                    continue
                # 客户端主动断开时借助非阻塞 peek 在 1 秒内归还 SSE 订阅名额，避免长期占用并发上限。
                readable, _, _ = select.select([self.connection], [], [], 0)
                if readable:
                    if not self.connection.recv(1, socket.MSG_PEEK):
                        return
                if time.monotonic() - last_ping >= SSE_KEEPALIVE_SECONDS:
                    self.wfile.write(b': ping\n\n')
                    self.wfile.flush()
                    last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return
        finally:
            engine.release_sse_slot()

    def _dispatch(self) -> None:
        server = self.server
        if not self._authenticated():
            self._reply(403, {'detail': '更新服务证明无效'})
            return
        try:
            if self.headers.get('Transfer-Encoding'):
                raise ValueError('更新接口不接受流式请求体')
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 <= length <= 8192:
                raise ValueError('更新请求超过大小限制')
            body = strict_json(self.rfile.read(length), 8192) if length else {}
            engine = server.engine
            if self.command == 'GET' and self.path == '/status':
                result = engine.status()
            elif self.command == 'GET' and self.path == '/releases':
                result = engine.releases()
            elif self.command == 'POST' and self.path == IMAGE_RETENTION_PATH:
                self._reply(200, engine.node_image_retention(body))
                return
            elif self.command == 'POST' and self.path == REMOTE_NODE_COMPLETED_PATH:
                self._reply(200, engine.complete_remote_node_rollout(body))
                return
            elif self.command == 'POST' and self.path == '/maintenance/stopped-environment':
                from system_update_stopped_host import stopped_evidence
                self._reply(200, stopped_evidence(engine, body))
                return
            elif self.command == 'POST' and self.path == '/check' and not body:
                result = engine.check()
            elif self.command == 'POST' and self.path in ('/prepare', '/install', '/rollback'):
                result = engine.submit(self.path[1:], body)
            elif re.fullmatch(r'/operations/[a-f0-9-]{36}', self.path) and self.command == 'GET':
                result = engine.operation(self.path.split('/')[2])
            elif re.fullmatch(r'/operations/[a-f0-9-]{36}/(cancel|recover)', self.path) and self.command == 'POST':
                _, _, identifier, action = self.path.split('/')
                result = engine.control(identifier, action, body)
            elif re.fullmatch(r'/operations/[a-f0-9-]{36}/retry-account', self.path) and self.command == 'POST':
                result = engine.retry_account(self.path.split('/')[2], body)
            else:
                self._reply(404, {'detail': '更新接口不存在'})
                return
            self._reply(202 if self.command == 'POST' else 200, result)
        except UpdateConflict as error:
            self._reply(409, {'detail': str(error)[:300]})
        except (ValueError, FileNotFoundError) as error:
            self._reply(400, {'detail': str(error)[:300] if isinstance(error, ValueError) else '更新材料缺失'})
        except Exception:
            self._reply(503, {'detail': '更新服务执行失败，持久状态仍可查询'})

    def _reply(self, status: int, value: dict) -> None:
        raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        """处理固定 GET 与实时事件流。@return None。"""
        if urlsplit(self.path).path == '/events':
            self._stream_events()
            return
        self.connection.settimeout(10)
        self._dispatch()

    def do_POST(self) -> None:
        """处理固定 POST。@return None。"""
        self.connection.settimeout(10)
        self._dispatch()


class UpdateServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """线程化私有 socket 服务，长更新在独立工作线程执行。"""
    daemon_threads = True


def main() -> None:
    """启动已接入部署的独立执行器。

    :return: None。
    """
    parser = argparse.ArgumentParser(description='v3 独立系统更新服务')
    parser.add_argument('--policy', type=Path, required=True)
    args = parser.parse_args()
    policy = validate_policy(strict_json(safe_read(args.policy, private=True)))
    root = Path(policy['state_root'])
    descriptor = os.open(root / 'service.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    engine = SystemUpdater(policy)
    if engine.state.get('bootstrap_pending'):
        raise ValueError('首次底座尚未完成 finalize，请先按接入操作单核验')
    token = safe_read(root / 'socket/token', 128, private=True).decode().strip()
    if not re.fullmatch(r'[a-f0-9]{64}', token):
        raise ValueError('更新服务令牌无效')
    socket_path = root / 'socket/updater.sock'
    if socket_path.exists():
        socket_path.unlink()
    server = UpdateServer(str(socket_path), UpdateHTTPHandler)
    os.chmod(socket_path, 0o600)
    server.token, server.engine = token, engine
    engine.resume()

    def cleanup_idle():
        while True:
            engine.cleanup_idle_images()
            time.sleep(IMAGE_PAGE_CONTINUE_SECONDS if engine.image_cleanup_cursor else IMAGE_IDLE_RECHECK_SECONDS)

    threading.Thread(target=cleanup_idle, daemon=True, name='v3-image-retention').start()

    def periodic():
        # 检查只更新提示；重启后的随机抖动避免多实例同步请求公开目录。
        while True:
            time.sleep(60 + secrets.randbelow(120))
            engine.check()
            time.sleep(6 * 3600)
    threading.Thread(target=periodic, daemon=True, name='v3-update-periodic').start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        os.close(descriptor)


if __name__ == '__main__':
    main()
