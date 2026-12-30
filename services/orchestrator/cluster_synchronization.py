"""节点组件自动换批、持久恢复与原账号停机保护。"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shlex
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from urllib.error import HTTPError

from docker import DockerClient
from docker.errors import DockerException, NotFound
from requests.exceptions import RequestException

from account_runtime import RuntimeBusy
from agy_node_contract import AgyControl, AgyLocation, AgyPreparation
from cli_preload import (
    CliVersionPrepareError,
    inspect_control_direct_versions,
    preload_cli_on_docker,
    valid_cli_version,
)
from cluster_deployment import (
    NodeImagePreparationError,
    image_config_digest,
    node_container_name,
    node_network_name,
    track_node_image_writes,
)
from cluster_ssh import NodeSshError
from tui_direct_version import DIRECT_CLI_VERSIONS
from cluster_execution import NodeInspection
from account_isolation import ISOLATION_VERSION, ROLE_COLUMNS, ROLE_LABELS
from cluster_environment import EnvironmentFence
from cluster_environment_control import RemoteEnvironmentControl
from cluster_environment_management import EnvironmentState, work_stop_owner
from cluster_image_cleanup import cleanup_node_candidates, cleanup_node_images, stopped_account_reference
from cluster_migration_errors import MigrationFailure
from cluster_migration_cleanup import MigrationCleanupSchedule, cleanup_terminal_migration
from cluster_migrations import pristine_target_migration, terminal_migration_page
from cluster_migration_maintenance import paused_migration_lease, paused_migration_record
from cluster_node_recovery import RESTORE_NODE_DATA
from cluster_profile_reader import profile_reader_source
from cluster_execution_store import NodeExecutions
from cluster_transport import NodeTransport, extract_binding_capabilities
from cluster_update_gate import NodeGateCommand
from credential_ownership import is_static_gateway_reconcile, ownership_blocks_maintenance, remote_matches_static_gateway_reconcile
from runtime_files import atomic_json, private_directory
from system_update_gate import UPDATE_GATE
from system_update_image_records import node_image_view, protection_keys
from system_update_rollout import (
    build_node_rollout_record,
    notify_remote_node_completed,
    tui_install_node,
    tui_install_record,
    tui_install_scope,
)
from tui_kernel_catalog import DIRECTORY as TUI_KERNEL_DIRECTORY
from tui_kernel_update import KERNEL_TIMEOUT, image_kernel_identity, kernel_command, kernel_receipt, rollout_request


_SYNC_INTERVAL = 15
_MIGRATION_PAGE_SIZE = 32
_ROLLING_BUSY_GRACE_SECONDS = 180


class NodeSynchronizationWait(RuntimeBusy):
    """节点同步等待实际活动收口，保留原任务供后台重试。"""


class NodeCliPreparationError(NodeImagePreparationError):
    """节点升级前预下载或校验 CLI 失败的受控错误，严禁暴露凭据或原始命令日志。

    :param cli_version: 失败的目标 CLI 版本号。
    :param reason_code: 受控失败枚举码。
    :param message: 脱敏后的中文说明。
    """

    def __init__(self, cli_version: str, reason_code: str, message: str) -> None:
        self.cli_version = cli_version
        self.reason_code = reason_code
        super().__init__(message)


class NodeAccountRestorePartialError(NodeImagePreparationError):
    """节点组件已切换但部分账号恢复失败，其余成功账号已恢复接单，失败账号保留待重试。

    :param failed_accounts: 脱敏后的失败账号记录列表。
    :param restored_count: 已成功恢复的账号数。
    :param total_count: 本次作业总账号数。
    """

    def __init__(self, failed_accounts: list[dict], restored_count: int, total_count: int) -> None:
        self.failed_accounts = list(failed_accounts)
        self.restored_count = restored_count
        self.total_count = total_count
        names = []
        for item in self.failed_accounts[:3]:
            label = str(item.get('name') or f"{item.get('kind', 'account')}#{item.get('account_id')}")
            reason = str(item.get('reason') or '').strip()
            version = item.get('cli_version')
            if reason:
                detail = reason if (not version or version in reason) else f'CLI {version}: {reason}'
                names.append(f'{label}（{detail}）')
            elif version:
                names.append(f'{label}（CLI {version}）')
            else:
                names.append(label)
        more = f' 等 {len(self.failed_accounts)} 个' if len(self.failed_accounts) > 3 else ''
        summary = f'部分账号恢复未完成（已恢复 {restored_count}/{total_count}，待重试 {len(self.failed_accounts)}）：{"、".join(names)}{more}'
        super().__init__(summary[:240])


def _sanitize_account_reason(error: Exception) -> str:
    """将单账号恢复异常收敛为脱敏中文短句，杜绝泄露代理凭据或私有路径。

    :param error: 原始异常对象。
    :return: 脱敏中文说明。
    """
    if isinstance(error, CliVersionPrepareError):
        return error.public_message()
    if isinstance(error, NodeSshError):
        return '节点环境准备超时' if error.reason == 'timeout' else str(error)
    if isinstance(error, RuntimeBusy):
        return '账号正忙或等待可用容量'
    if isinstance(error, MigrationFailure):
        return str(error)[:160]
    if isinstance(error, ValueError):
        text = str(error).strip()
        if text and len(text) <= 120 and not any(token in text for token in ('://', 'Bearer', '/data/', '/root/', 'http', '@', '\n', '\r')):
            return text
    return '账号环境恢复失败，请核对后重试'


class NodeSynchronization:
    """在原节点归属下协调组件换批。:param service: 中央节点服务。:param runtime: 原运行时。:param gateway: 网关。:param quota: 原额度身份读取器。"""

    def __init__(self, service, runtime, gateway, quota, version=None) -> None:
        """保存原运行依赖。:param service: 节点服务。:param runtime: 原运行时。:param gateway: 原网关。:param quota: 身份读取。:param version: CLI版本读取。:return: None。"""
        self.service, self.runtime, self.gateway, self.quota = service, runtime, gateway, quota
        self.version = version
        self.boot_id = uuid.uuid4().hex
        self.image_proofs = {}
        self.migration_cleanup_cursor = ''
        self.migration_cleanup_schedule = MigrationCleanupSchedule()
        self.image_cleanup_cursors = {}
        self.image_candidate_cooldowns = {}
        self.cancelled_platforms = set()
        self.stopping = threading.Event()
        self.wakeup = threading.Event()
        self.slots = threading.BoundedSemaphore(2)
        self.thread = threading.Thread(target=self._watch, name='cluster-node-sync', daemon=True)

    def start(self) -> None:
        """启动已托管节点的目标批次核对。:return: None。"""
        self.thread.start()

    def wake(self) -> None:
        """立即唤醒后台同步巡检线程，无需等待下一轮固定轮询间隔。:return: None。"""
        self.wakeup.set()

    def close(self) -> None:
        """停止新同步，保留原私有日志。:return: None。"""
        self.stopping.set()
        self.wakeup.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def _watch(self) -> None:
        while not self.stopping.is_set():
            self.wakeup.clear()
            try:
                self.service.resume_removals()
                self.synchronize()
            except Exception:
                # 单个不可用节点的实际原因由各自安装作业持久化，扫描不会影响其他节点。
                pass
            try:
                self._cleanup_migrations()
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                # 某项历史证据暂不可读时，下一轮继续，镜像和组件巡检保持独立。
                pass
            try:
                self._cleanup_ready_nodes()
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                pass
            self.wakeup.wait(_SYNC_INTERVAL)

    def _cleanup_migrations(self) -> None:
        if UPDATE_GATE.state()['phase'] != 'idle':
            return
        page = terminal_migration_page(self.service.store, self.migration_cleanup_cursor, _MIGRATION_PAGE_SIZE)
        deadline = time.monotonic() + _SYNC_INTERVAL
        for operation_id in page:
            if self.stopping.is_set() or UPDATE_GATE.state()['phase'] != 'idle' or time.monotonic() >= deadline:
                return
            cleanup_terminal_migration(self.service, self.runtime, operation_id, UPDATE_GATE,
                schedule=self.migration_cleanup_schedule)
            self.migration_cleanup_cursor = operation_id
        if len(page) < _MIGRATION_PAGE_SIZE:
            self.migration_cleanup_cursor = ''

    def _cleanup_ready_nodes(self) -> None:
        if UPDATE_GATE.state()['phase'] != 'idle':
            return
        for row in self.service.store.list():
            saved = row.get('preparation') or {}
            if self.stopping.is_set():
                return
            if row['kind'] != 'ssh' or row.get('removal') or not (saved.get('release') or saved.get('current_release')
                    or saved.get('original_preparation')):
                continue
            with self.service.lock:
                lock = self.service.operation_locks.setdefault(row['id'], threading.Lock())
            if not lock.acquire(blocking=False):
                continue
            try:
                current = self.service.store.get(row['id'])
                if current['revision'] != row['revision']:
                    continue
                with UPDATE_GATE.admission('cluster-node-image-cleanup'):
                    host_scope, view = None, None
                    if os.environ.get('V3_UPDATE_SOCKET_DIR'):
                        host_scope = {**current, 'config_sha256': hashlib.sha256(current['config_json'].encode()).hexdigest()}
                        view = node_image_view(self.runtime.deployment, host_scope, self.image_cleanup_cursors.get(row['id']))
                        self.image_cleanup_cursors[row['id']] = view['next']
                    try:
                        cleanup_node_images(self.service, row['id'], self.runtime.deployment, self.runtime.release_id,
                            host_scope=host_scope)
                    finally:
                        version = (current['node_key'], current['revision'], current['config_json'], current['preparation_json'],
                            (view or {}).get('revision'), frozenset(protection_keys((view or {}).get('protected', ()))))
                        previous, cooldowns = self.image_candidate_cooldowns.get(row['id'], (None, {}))
                        if previous != version:
                            cooldowns = {}
                            self.image_candidate_cooldowns[row['id']] = (version, cooldowns)
                        cleanup_node_candidates(self.service, current, self.runtime.deployment, self.runtime.release_id,
                            host_scope=host_scope, view=view, cooldowns=cooldowns)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, DockerException, RequestException):
                # 原维护目录暂不可读或平台正在切换时，保留原证据供下次扫描。
                continue
            finally:
                lock.release()

    def synchronize(self, *, explicit: bool = False) -> list[dict]:
        """提交当前目标的节点后台同步。

        :param explicit: 管理员显式统一同步，包含首次节点。
        :return: 当前公开节点状态。
        """
        gate = UPDATE_GATE.state()
        for row in self.service.store.list():
            saved = row.get('preparation') or {}
            if row['kind'] != 'ssh' or row.get('removal') or self.stopping.is_set():
                continue
            managed = bool(saved.get('release') or saved.get('target_release') or row.get('account_count'))
            due = saved.get('retry_at', 0) <= time.time()
            needed = saved.get('release') != self.runtime.release_id or saved.get('state') != 'prepared'
            if not explicit and (not managed or not due or not needed):
                continue
            try:
                maintenance = None
                if gate.get('phase') == 'blocked':
                    path = self.service.connection(row['id']).private / 'maintenance/current.json'
                    if not path.exists():
                        continue
                    job = json.loads(path.read_text())
                    if (job.get('phase') in ('rolled_back', 'platform_restored')
                            or job.get('target_release') != self.runtime.release_id
                            or job.get('resume_boot_id') != self.boot_id):
                        continue
                    if (job.get('platform_operation') != gate.get('operation_id')
                            or job.get('platform_epoch') != gate.get('epoch')):
                        continue
                    maintenance = {'operation_id': gate['operation_id'], 'epoch': gate['epoch']}
                if maintenance is None:
                    self.service.prepare_node(row['id'], row['revision'], automatic=True)
                else:
                    self.service.prepare_node(row['id'], row['revision'], automatic=True, maintenance=maintenance)
            except (ValueError, RuntimeError, OSError):
                continue
        return self.service.store.list()

    def status(self, node_id: int, revision: int, phase: str, *, reason: str | None = None,
               current_release: str | None = None, account_release: str | None = None) -> None:
        """持久保存公开阶段，原接单偏好独立保留。

        :param node_id: 原节点。
        :param revision: 原配置版本。
        :param phase: 当前步骤。
        :param reason: 固定说明。
        :param current_release: 已核对原批次。
        :param account_release: 控制组件实际选定的账号镜像批次。
        :return: None。
        """
        previous_row = self.service.store.get(node_id)
        previous = json.loads(previous_row['preparation_json']) if previous_row['preparation_json'] else {}
        original = previous.get('original_preparation') or previous
        state = {'state': 'preparing', 'phase': phase, 'target_release': previous.get('target_release') or self.runtime.release_id,
            'original_preparation': original,
            'current_release': current_release}
        if account_release:
            state['account_release'] = account_release
        # 仅在尚未进入 draining 停机且无未收口维护日志的只读预检/预下载阶段保留原已验证运行发行，重入 restoring 绝不回写旧 release。
        if (phase in ('checking', 'prefetching', 'prefetching_cli')
                and original.get('state') == 'prepared'
                and not self.service._has_unfinished_maintenance(previous_row['node_key'])):
            for key in ('release', 'account_release', 'account_image_id', 'account_reference'):
                if original.get(key) is not None:
                    state[key] = original[key]
        if reason:
            state['reason'] = reason
        if not self.service.store.save_preparation(node_id, revision, state):
            raise ValueError('节点同步期间配置已变化')

    def _cleanup_deleted_draft_roles(self, node_id, node_key, environment_id, containers):
        """核对旧版已保存草稿的删除记录与实际停止容器。@param node_id 原节点。@param node_key 节点身份。@param environment_id 原环境。@param containers 本轮列出的角色。@return 是否已清理。"""
        if not isinstance(environment_id, str) or not re.fullmatch('[a-f0-9]{32}', environment_id):
            return False
        connection = self.service.store.database()
        try:
            row = connection.execute("SELECT e.*,d.record_json,d.operation_id FROM account_environments e "
                "JOIN node_login_drafts d ON d.environment_id=e.environment_id AND d.saved_account_id=e.account_id "
                "LEFT JOIN accounts a ON a.id=e.account_id WHERE e.environment_id=? AND d.node_id=? "
                "AND d.phase='closed' AND e.state='stopped' AND (a.id IS NULL OR a.deleted_at IS NOT NULL) "
                "AND NOT EXISTS (SELECT 1 FROM account_node_assignments b WHERE b.account_id=e.account_id "
                "AND (b.node_id<>d.node_id OR b.phase<>'ready'))", (environment_id,node_id)).fetchone()
        finally:
            connection.close()
        if row is None:
            return False
        draft = json.loads(row['record_json'])
        activation = draft.get('activation') or {}
        request = activation.get('request') or {}
        scope = request.get('scope') or {}
        if (activation.get('phase') != 'activated' or request.get('account_id') != row['account_id']
                or any(scope.get(k) != v for k,v in {'node_key':node_key,'environment_id':environment_id,
                    'name':row['name'],'operation_id':row['operation_id']}.items())):
            return False
        labels = {'vibebench.product':'v3', 'vibebench.deployment':self.runtime.deployment,
            'vibebench.cluster-node':node_key, 'vibebench.environment':environment_id}
        role_ids = {ROLE_LABELS[k]:row[column] for k,column in ROLE_COLUMNS.items()}
        # 批量核验通过后才移除。中途断线时，剩余角色仍需分别匹配原始完整 ID。
        for obj in containers:
            obj.reload()
            state = obj.attrs.get('State', {})
            if (not obj.id or role_ids.get(obj.labels.get('vibebench.role')) != obj.id
                    or any(obj.labels.get(k) != v for k,v in labels.items())
                    or state.get('Running') is not False or state.get('Pid') != 0):
                raise NodeSynchronizationWait('已删除账号的节点角色归属或实际停止状态待核对')
        for obj in sorted(containers, key=lambda c: c.labels['vibebench.role'] == ROLE_LABELS['network']):
            try:
                obj.remove()
            except NotFound:
                pass
        connection = self.service.store.database()
        try:
            with connection:
                result = connection.execute("UPDATE account_environments SET account_id=NULL,name='retired:' || environment_id,"
                    "state='retired',container_id=NULL,network_container_id=NULL,sender_container_id=NULL "
                    "WHERE environment_id=? AND account_id=? AND name=? AND generation=? AND state='stopped' "
                    "AND container_id IS ? AND network_container_id IS ? AND sender_container_id IS ? "
                    "AND NOT EXISTS (SELECT 1 FROM accounts WHERE id=? AND deleted_at IS NULL)",
                    (environment_id,row['account_id'],row['name'],row['generation'],row['container_id'],
                     row['network_container_id'],row['sender_container_id'],row['account_id']))
                if result.rowcount != 1:
                    raise NodeSynchronizationWait('原账号的历史环境登记已变化，需要重新核对')
        finally:
            connection.close()
        return True

    def _historical_environment(self, node, control: str, node_id: int, environment_id: str) -> bool:
        """核对终态迁移留下的停止副本。:param node: SSH连接。:param control: 原控制容器。:param node_id: 当前节点。:param environment_id: 历史环境。:return: 收据及实际停止证明是否一致。"""
        if not isinstance(environment_id, str) or not re.fullmatch('[a-f0-9]{32}', environment_id):
            return False
        connection = self.service.store.database()
        try:
            pending = [dict(value) for value in connection.execute("SELECT * FROM node_migrations "
                "WHERE (source_node_id=? OR target_node_id=?) AND phase='reconcile'", (node_id, node_id))]
        finally:
            connection.close()
        for migration in pending:
            record = paused_migration_record(migration)
            if record and record.get('environment_id') == environment_id:
                if self._paused_environment(migration, node_id):
                    return True
        script = ('import json,sys;from pathlib import Path;from account_runtime import _read_json;'
            'v=json.load(sys.stdin);print(json.dumps(_read_json(Path(v["root"])/"environments"/v["environment_id"]/"runtime/node-fence.json")))')
        try:
            fence = json.loads(node._command(shlex.join(['docker', 'exec', '-i', control, 'python3', '-c', script]),
                data=json.dumps({'root': '/data', 'environment_id': environment_id}).encode(), timeout=15, maximum_output=16384))
            connection = self.service.store.database()
            try:
                stored = connection.execute("SELECT * FROM node_migrations WHERE operation_id=? AND "
                    "((source_node_id=? AND phase='completed') OR (target_node_id=? AND phase='cancelled'))",
                    (fence.get('operation_id'), node_id, node_id)).fetchone()
                if stored is None and self.service.store.has_agy_nodes(connection):
                    stored = connection.execute("SELECT * FROM agy_node_migrations WHERE operation_id=? AND "
                        "((source_node_id=? AND phase='completed') OR (target_node_id=? AND phase='cancelled'))",
                        (fence.get('operation_id'), node_id, node_id)).fetchone()
            finally:
                connection.close()
            if stored is None:
                return False
            record = json.loads(stored['record_json'])
            if not (fence.get('phase') == 'fenced' and fence.get('environment_id') == environment_id
                and fence.get('account_id') == stored['account_id'] and record.get('environment_id') == environment_id
                and fence.get('node_key') == node.node_key):
                return False
            if stored['phase'] == 'completed':
                return (fence.get('generation') == record.get('source_generation')
                    and fence.get('assignment_revision') == record.get('source_revision'))
            # 取消会保留已停止的目标及资料，中央零归属不表示这些副本缺少所有者。
            revision = record['source_revision'] + 1
            receipt = {'operation_id': stored['operation_id'], 'account_id': stored['account_id'],
                'environment_id': environment_id, 'revision': revision, 'phase': 'revoked'}
            if (record.get('last_confirmed_phase') != 'cancelled'
                    or record.get('receipts', {}).get('target_revoked') != {**receipt, 'node_id': node_id}
                    or fence.get('assignment_revision') != revision):
                return False
            script = ('import json,sys;from pathlib import Path;from account_runtime import _read_json;'
                'v=json.load(sys.stdin);p=Path(v["root"]);print(json.dumps({'
                '"target":_read_json(p/"environments"/v["environment_id"]/"runtime/node-migration-target.json"),'
                '"revoked":_read_json(p/"node-migrations"/v["operation_id"]/"revoked.json")}))')
            proof = json.loads(node._command(shlex.join(['docker', 'exec', '-i', control, 'python3', '-c', script]),
                data=json.dumps({'root': '/data', 'environment_id': environment_id, 'operation_id': stored['operation_id']}).encode(),
                timeout=15, maximum_output=16384))
            expected = {**receipt, 'protocol': 1, 'node_key': node.node_key}
            if (not isinstance(proof, dict) or not isinstance(proof.get('target'), dict)
                    or proof.get('revoked') != expected
                    or any(proof['target'].get(key) != value for key, value in {
                        **expected, 'source_generation': record['source_generation']}.items())):
                return False
            labels = ['vibebench.product=v3', 'vibebench.deployment=' + self.runtime.deployment,
                'vibebench.cluster-node=' + node.node_key, 'vibebench.environment=' + environment_id]
            stopped = fence.get('stopped_containers')
            if not isinstance(stopped, list) or not all(isinstance(value, str) for value in stopped):
                return False
            for container in self.service.docker(node_id).containers.list(all=True, filters={'label': labels}):
                container.reload()
                state = container.attrs.get('State', {})
                if (container.id not in stopped or container.labels.get('vibebench.role') not in ROLE_LABELS.values()
                        or state.get('Running') is not False or state.get('Pid') != 0):
                    return False
            return True
        except (ValueError, OSError, RuntimeError):
            return False

    def _paused_environment(self, migration: dict, node_id: int) -> bool:
        record = paused_migration_record(migration)
        if record is None:
            return False
        node = self.service.store.get(node_id)
        environment_id = record.get('environment_id')
        if not isinstance(environment_id, str) or not re.fullmatch('[a-f0-9]{32}', environment_id):
            return False
        connection = self.service.store.database()
        try:
            environment = connection.execute('SELECT * FROM account_environments WHERE account_id=?',
                (migration['account_id'],)).fetchone()
            account = connection.execute('SELECT cc2api_account_id FROM accounts WHERE id=?',
                (migration['account_id'],)).fetchone()
        finally:
            connection.close()
        if (environment is None or account is None or self.service.transports.account_streams(migration['account_id'])
                or NodeExecutions(self.service.store, self.runtime.release_id).active(migration['account_id'])):
            return False
        owner = getattr(self.runtime, 'credential_ownership', None)
        if owner:
            state = owner.state(migration['account_id'])
            # 静态等待人工重授权的网关持有对账态不涉及活跃交接或本地刷新写入，允许继续校验暂停迁移。
            if ownership_blocks_maintenance(state):
                return False
        lease = (self.gateway._request('GET', f'/admin/runtime/accounts/{account["cc2api_account_id"]}/lease')
            if account['cc2api_account_id'] is not None else {'active': 0, 'waiting': 0, 'importing': 0, 'holders': []})
        if paused_migration_lease(self.service.store.database, dict(environment), lease) is None:
            return False
        source = migration['source_node_id'] == node_id
        config = json.loads(node['config_json'])
        expected = {'operation_id': migration['operation_id'], 'environment_id': environment_id,
            'account_id': migration['account_id'], 'node_key': node['node_key']}
        if source:
            expected.update(phase='fenced', generation=record['source_generation'], assignment_revision=record['source_revision'])
        else:
            expected.update(revision=record['source_revision'] + 1, source_generation=record['source_generation'])
        script = '''import json,os,sys
from pathlib import Path
value=json.load(sys.stdin)
root=Path(value['root'])/'environments'/value['expected']['environment_id']
valid=not value['source'] and not root.exists() and not root.is_symlink()
if root.is_dir() and not root.is_symlink():
    path=root/'runtime'/('node-fence.json' if value['source'] else 'node-migration-target.json')
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
        marker=json.loads(stream.read(16385))
    valid=all(marker.get(key)==item for key,item in value['expected'].items())
    if not value['source']:
        valid=valid and marker.get('phase') in ('published','prepared')
print(json.dumps({'paused':valid,'environment':root.exists()}))
'''
        proof = json.loads(self.service.connection(node_id)._command('python3 -c ' + shlex.quote(script),
            data=json.dumps({'root': config['data_root'], 'source': source, 'expected': expected}).encode(),
            timeout=15, maximum_output=1024))
        if proof.get('paused') is not True:
            return False
        labels = ['vibebench.product=v3', 'vibebench.deployment=' + self.runtime.deployment,
            'vibebench.cluster-node=' + node['node_key'], 'vibebench.environment=' + environment_id]
        containers = self.service.docker(node_id).containers.list(all=True, filters={'label': labels})
        if containers and proof.get('environment') is not True:
            return False
        if source and {container.id for container in containers} != {
                environment[column] for column in ROLE_COLUMNS.values() if environment[column]}:
            return False
        for container in containers:
            container.reload()
            state = container.attrs.get('State', {})
            if (container.labels.get('vibebench.role') not in ROLE_LABELS.values()
                    or state.get('Running') is not False or state.get('Pid') != 0):
                return False
        return True

    def _rows(self, node_id: int, *, allow_api_streams: bool = False) -> list[dict]:
        connection = self.service.store.database()
        try:
            if self.service.store.has_agy_nodes(connection) and connection.execute(
                    "SELECT 1 FROM agy_node_migrations WHERE (source_node_id=? OR target_node_id=?) "
                    "AND phase NOT IN ('completed','cancelled')", (node_id, node_id)).fetchone():
                raise NodeSynchronizationWait('节点仍有未结束的 AGY 迁移，请先完成原迁移')
            migrations = [dict(value) for value in connection.execute("SELECT * FROM node_migrations WHERE (source_node_id=? OR target_node_id=?) "
                "AND phase NOT IN ('completed','cancelled')", (node_id, node_id))]
            paused = [value for value in migrations if paused_migration_record(value) is not None
                and self._paused_environment(value, node_id)]
            migrations = [value for value in migrations if value not in paused]
            if any(not pristine_target_migration(value, node_id) for value in migrations):
                raise NodeSynchronizationWait('节点仍有源或目标迁移，请先完成原迁移')
            if migrations:
                node = self.service.connection(node_id)
                name = node_container_name(self.runtime.deployment, self.service.store.get(node_id)['node_key'])
                script = ('import json,sys;from pathlib import Path;v=json.load(sys.stdin);'
                    'print(json.dumps({"pristine":all(not (Path("/data/node-migrations")/op).exists() '
                    'and not (Path("/data/node-migrations")/op).is_symlink() for op in v["operations"])}))')
                observed = json.loads(node._command(shlex.join(['docker', 'exec', '-i', name, 'python3', '-c', script]),
                    data=json.dumps({'operations': [value['operation_id'] for value in migrations]}).encode(),
                    timeout=15, maximum_output=1024))
                if observed != {'pristine': True}:
                    raise NodeSynchronizationWait('原迁移目标已有暂存资料，请完成原操作后同步')
            if connection.execute("SELECT 1 FROM node_login_drafts WHERE node_id=? AND phase<>'closed' LIMIT 1",
                    (node_id,)).fetchone():
                raise NodeSynchronizationWait('节点仍有登录草稿或未确认授权，请先收口原操作')
            accounts = [dict(row) for row in connection.execute('SELECT a.*,b.revision AS assignment_revision,b.phase AS assignment_phase '
                'FROM accounts a JOIN account_node_assignments b ON b.account_id=a.id WHERE b.node_id=?', (node_id,))]
            result = []
            for account in accounts:
                if any(value['account_id'] == account['id'] for value in paused):
                    # 已暂停的源保持原隔离和租约；只换组件并原地保留资料，不重建或激活该账号。
                    continue
                environment = connection.execute('SELECT * FROM account_environments WHERE account_id=?', (account['id'],)).fetchone()
                if environment is not None:
                    result.append({'account': account, 'environment': dict(environment)})
        finally:
            connection.close()
        for item in result:
            self._check_cc_idle(item['account'], allow_api_streams=allow_api_streams)
        return result

    def _check_cc_idle(self, account: dict, *, allow_api_streams: bool = False) -> None:
        """初次排空与恢复重试共用的中央空闲检查。

        :param account: 原节点账号。
        :param allow_api_streams: 逐号滚动模式仅豁免 API 在途流（因热换 node-control 不中断 API 容器），
            仍严格保留 CLI/项目终端作业（NodeExecutions）、分配阶段与凭据交接保护。
        :return: 无，活动期间等待。
        """
        api_busy = (not allow_api_streams) and bool(self.service.transports.account_streams(account['id']))
        if (account['assignment_phase'] != 'ready' or api_busy
                or NodeExecutions(self.service.store, self.runtime.release_id).active(account['id'])):
            raise NodeSynchronizationWait('节点仍有已登记工作或连接，正在等待原工作完成')
        owner = getattr(self.runtime, 'credential_ownership', None)
        # 静态等待人工重授权的网关持有对账态不阻塞同步，在途交接和刷新仍须等待。
        if owner and account.get('deleted_at') is None and ownership_blocks_maintenance(owner.state(account['id'])):
            raise NodeSynchronizationWait('节点账号仍有凭据交接或刷新待确认')

    def _agy_rows(self, node_id: int, *, allow_api_streams: bool = False) -> list[dict]:
        """读取节点上活跃的 AGY 网关账号归属并核对无在途流或删除操作。

        :param node_id: 目标 SSH 节点 ID。
        :param allow_api_streams: 逐号滚动模式仅豁免 API 在途流，仍保留归属维护与删除拦截。
        :return: 需随节点原地停机与恢复的 AGY 账号清单。
        """
        connection = self.service.store.database()
        try:
            if not self.service.store.has_agy_nodes(connection):
                return []
            if connection.execute("SELECT 1 FROM agy_node_migrations WHERE (source_node_id=? OR target_node_id=?) "
                    "AND phase NOT IN ('completed','cancelled')", (node_id, node_id)).fetchone():
                raise NodeSynchronizationWait('节点仍有未结束的 AGY 迁移，请先完成原迁移')
            rows = [dict(row) for row in connection.execute(
                'SELECT b.account_id,b.revision AS assignment_revision,b.phase AS assignment_phase,'
                'e.*,p.gateway_account_id,p.platform FROM agy_node_assignments b '
                'JOIN platform_api_environments p ON p.gateway_account_id=b.account_id '
                'JOIN account_environments e ON e.environment_id=p.environment_id '
                "WHERE b.node_id=? AND b.phase<>'retired' ORDER BY b.account_id", (node_id,))]
        finally:
            connection.close()
        result = []
        for row in rows:
            account_id = row['account_id']
            environment = {key: value for key, value in row.items()
                if key not in ('account_id', 'assignment_revision', 'assignment_phase')}
            environment['account_id'] = None
            if row['assignment_phase'] != 'ready':
                raise NodeSynchronizationWait('节点 AGY 账号归属正在维护，等待原操作完成')
            if 'agy_account_deletion' in json.loads(environment.get('fingerprint_json') or '{}'):
                raise NodeSynchronizationWait('节点 AGY 账号正在删除，等待清理完成')
            if (not allow_api_streams) and self.service.transports.account_streams(account_id, agy=True):
                raise NodeSynchronizationWait('节点 AGY 账号仍有在途连接，正在等待原工作完成')
            result.append({'account_id': account_id, 'assignment_revision': row['assignment_revision'],
                'assignment_phase': row['assignment_phase'], 'environment': environment})
        return result

    @contextmanager
    def _agy_lease(self, item: dict, job: dict):
        """在节点组件换批期间持有单个 AGY 账号的网关排他维护租约。

        :param item: AGY 归属条目。
        :param job: 当前持久节点维护日志。
        :return: 心跳健康核对回调。
        """
        if job.get('platform_operation'):
            self._check_platform(job)
            yield lambda: self._check_platform(job)
            return
        account_id = item['account_id']
        path = f'/admin/runtime/accounts/{account_id}/lease'
        # 网关对 AGY 账号仅开放 maintenance: 或 node-migration: 前缀；节点原地同步固定使用 maintenance:node-sync:。
        owner = 'maintenance:node-sync:' + job['job_id'] + ':agy:' + str(account_id)
        proof = job.setdefault('agy_leases', {}).get(str(account_id))
        def request_lease(method: str, body: dict | None = None) -> dict:
            try:
                return self.gateway._request(method, path, body) if body is not None else self.gateway._request(method, path)
            except Exception as error:
                cause = error.__cause__ if not isinstance(error, HTTPError) else error
                if isinstance(cause, HTTPError) and cause.code == 404:
                    raise NodeSynchronizationWait('节点 AGY 账号正在退役清理，等待归档完成') from None
                raise

        snapshot = request_lease('GET')
        if snapshot.get('agy_pending') is True:
            if proof and any(all(holder.get(key) == value for key, value in proof.items())
                             for holder in snapshot.get('holders', [])):
                request_lease('POST', {'operation': 'release', **proof})
                if job.get('agy_leases', {}).get(str(account_id)) == proof:
                    job['agy_leases'].pop(str(account_id), None)
                    self._save(job)
            raise NodeSynchronizationWait('原 AGY 活跃回执仍需在源节点收口')
        holders = snapshot.get('holders')
        if holders:
            if (proof is None or len(holders) != 1 or any(holders[0].get(key) != proof[key] for key in ('owner', 'generation'))
                    or snapshot.get('active') != 0):
                raise NodeSynchronizationWait('节点 AGY 账号仍有 API 或原租约，等待原工作收口')
            request_lease('POST', {'operation': 'release', **proof})
            if job.get('agy_leases', {}).get(str(account_id)) == proof:
                job['agy_leases'].pop(str(account_id), None)
                self._save(job)
        snapshot = request_lease('POST', {'operation': 'prepare', 'owner': owner})
        holders = snapshot.get('holders')
        if not isinstance(holders, list) or len(holders) != 1 or holders[0].get('owner') != owner:
            raise NodeSynchronizationWait('节点 AGY 账号 API 排空尚未确认，继续等待')
        proof = {key: holders[0][key] for key in ('owner', 'generation')}
        job['agy_leases'][str(account_id)] = proof
        self._save(job)
        if snapshot.get('active') != 0 or snapshot.get('importing') != 0:
            raise NodeSynchronizationWait('节点 AGY 账号 API 排空尚未确认，继续等待')
        try:
            request_lease('POST', {'operation': 'claim', **proof})
        except Exception as error:
            cause = error.__cause__ if not isinstance(error, HTTPError) else error
            latest = request_lease('GET')
            held = any(
                all(holder.get(key) == value for key, value in proof.items())
                for holder in latest.get('holders', [])
            )
            # claim 未生效（典型如 agy_pending 返 503）时必须立刻归还刚建的 draining 租约，
            # 防止遗留孤儿排他租约在重试退避期锁死账号并导致 429/503。
            if held and (latest.get('lease') or {}).get('phase') == 'draining':
                request_lease('POST', {'operation': 'release', **proof})
                if job.get('agy_leases', {}).get(str(account_id)) == proof:
                    job['agy_leases'].pop(str(account_id), None)
                    self._save(job)
            if latest.get('agy_pending') is True or (
                isinstance(cause, HTTPError) and cause.code == 503
            ):
                raise NodeSynchronizationWait('原 AGY 活跃回执仍需在源节点收口') from None
            raise
        stopped, failed = threading.Event(), threading.Event()

        def heartbeat():
            while not stopped.wait(5):
                try:
                    current = self.gateway._request('POST', path, {'operation': 'heartbeat', **proof})
                    if not any(all(entry.get(key) == value for key, value in proof.items()) for entry in current.get('holders', [])):
                        failed.set()
                        return
                except Exception:
                    failed.set()
                    return

        def check():
            if failed.is_set() or self.stopping.is_set():
                raise NodeSynchronizationWait('节点 AGY 维护租约已中断，原资料保留待核对')

        thread = threading.Thread(target=heartbeat, name='cluster-node-sync-agy-lease', daemon=True)
        thread.start()
        body_exc = False
        try:
            yield check
        except BaseException:
            body_exc = True
            raise
        finally:
            stopped.set()
            thread.join(timeout=10)
            if not failed.is_set() and not thread.is_alive():
                self.gateway._request('POST', path, {'operation': 'release', **proof})
                # 仅在网关确认归还租约后才清除持久化证明，防止释放前崩溃遗留永久 503 租约。
                if job.get('agy_leases', {}).get(str(account_id)) == proof:
                    job['agy_leases'].pop(str(account_id), None)
                    self._save_job(job)
            elif not body_exc:
                # 心跳已失联或未按时收口，必须显式上报释放未确认，杜绝静默返回误记完成。
                raise NodeSynchronizationWait('节点 AGY 维护租约心跳中断，释放未确认待补归还')

    def _check_platform(self, job: dict) -> None:
        gate = UPDATE_GATE.state()
        peer = self.gateway._request('GET', '/admin/runtime/system-update/status')
        if (self.stopping.is_set() or gate.get('phase') != 'blocked' or peer.get('phase') != 'blocked' or peer.get('active') != 0
                or gate.get('operation_id') != job['platform_operation'] or peer.get('operation_id') != job['platform_operation']
                or gate.get('epoch') != job['platform_epoch'] or peer.get('epoch') != job['platform_epoch']):
            raise NodeSynchronizationWait('节点平台维护的原门禁或代次已变化')

    def _install_gate(self, node, container: str, job: dict, action: str) -> dict:
        # 旧代理先关闭本地准入并确认自身计数为零，首升停止程序才可借用原磁盘锁。
        identity = {'operation_id': job['tui_install']['operation_id'], 'epoch': str(uuid.UUID(job['job_id']))}
        gate = job.get('tui_install_gate')
        if gate is not None and gate.get('released'):
            if action == 'release':
                return identity
            raise ValueError('本次节点安装门禁已释放')
        command = NodeGateCommand(action='read', deployment=self.runtime.deployment, node_key=job['node_key'],
            **identity, target_release=job['target_release'], created_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        if gate is None:
            observed = node.execution_environment(container, command.model_dump(), 'platform-gate')
            if (observed.get('phase') != 'idle' or observed.get('node_key') != job['node_key']
                    or observed.get('deployment') != self.runtime.deployment or observed.get('active') != 0):
                raise NodeSynchronizationWait('原节点仍有已登记工作或维护，等待实际活动结束')
            gate = job['tui_install_gate'] = {'revision': observed['revision'], 'released': False}
            self._save(job)
        command = NodeGateCommand.model_validate({**command.model_dump(), 'action': action,
            'expected_revision': gate['revision']})
        result = node.execution_environment(container, command.model_dump(), 'platform-gate')
        phase = 'blocked' if action == 'freeze' else 'idle'
        owner = identity['operation_id'] if action == 'freeze' else None
        if (result.get('phase') != phase or result.get('operation_id') != owner
                or result.get('epoch') != identity['epoch'] or result.get('active') != 0
                or result.get('node_key') != job['node_key'] or result.get('deployment') != self.runtime.deployment):
            raise NodeSynchronizationWait('原节点安装门禁正在等待实际活动结束')
        if action == 'release':
            gate['released'] = True
            self._save(job)
        return identity

    def _install_account_scope(self, job: dict, account: dict, environment: dict) -> dict | None:
        entry = (job.get('tui_install_environments') or {}).get(environment['environment_id'])
        if (entry and entry['account_id'] == account['id'] and entry['gateway_account_id'] == account['cc2api_account_id']
                and entry['generation'] == environment['generation']):
            return tui_install_scope(job['tui_install'], environment, node_id=job['node_id'])
        return None

    def _static_gateway_reconcile_state(self, account: dict) -> dict | None:
        """读取并核对账号是否处于静态等待人工重授权的网关持有对账态。

        :param account: 中央账号快照。
        :return: 属于静态网关待重授权对账态时返回归属记录，否则返回 ``None``。
        """
        owner = getattr(self.runtime, 'credential_ownership', None)
        if not owner or account.get('deleted_at') is not None or account.get('id') is None:
            return None
        state = owner.state(account['id'])
        return state if is_static_gateway_reconcile(state) else None

    @staticmethod
    def _lease_snapshot_idle(snapshot: dict) -> bool:
        """核验网关租约快照没有任何在途活动、等待、导入、租约或未收口工具轮。

        :param snapshot: 网关 ``GET /admin/runtime/accounts/{id}/lease`` 响应。
        :return: 完全空闲时返回 ``True``，否则返回 ``False``。
        """
        return not (
            snapshot.get('active')
            or snapshot.get('waiting')
            or snapshot.get('importing')
            or snapshot.get('lease')
            or snapshot.get('holders')
            or snapshot.get('tui_pending') is True
        )

    def _finish_work_stop(self, account: dict, job: dict, holder: dict) -> bool:
        """排空时接续同一环境遗留的停用许可。@param account 冻结账号。@param job 持锁的安装操作。
        @param holder 实际独占许可。@return 是否需要重新读取许可。
        """
        connection = self.service.store.database()
        try:
            saved = connection.execute('SELECT value FROM app_settings WHERE key=?',
                (f"account_work_control:{account['id']}",)).fetchone()
        finally:
            connection.close()
        operation = json.loads(saved['value']) if saved else {}
        stop_id = operation.get('stop_id') or operation.get('id')
        if (not stop_id or operation.get('gateway_account_id') != account['cc2api_account_id']
                or operation.get('phase') not in ('pending', 'reconcile')):
            return False
        environment = next(item['environment'] for item in job['accounts'] if item['account']['id'] == account['id'])
        scope = EnvironmentState(node_key=job['node_key'], account_id=account['id'],
            gateway_account_id=account['cc2api_account_id'], assignment_revision=account['assignment_revision'],
            environment_id=environment['environment_id'])
        if holder.get('owner') != work_stop_owner(scope, environment['generation'], stop_id):
            return False
        # 此时后台账号操作已在等节点就绪。安装方持有节点锁，负责按原停机回执释放许可，不另起停机。
        control = RemoteEnvironmentControl(self.service, self.runtime, self.gateway, self.quota, draining_job=job)
        try:
            control.call(environment, 'environment-maintenance',
                {'operation': 'stop', 'expected_generation': environment['generation']}, work_stop=stop_id, recover_only=True)
        except RuntimeBusy as error:
            raise NodeSynchronizationWait('正在核对原账号停机结果') from error
        return True

    @contextmanager
    def _lease(self, account: dict, job: dict, *, allow_install_scope: bool = True):
        if job.get('platform_operation'):
            self._check_platform(job)
            yield lambda: self._check_platform(job)
            return
        remote_id = account.get('cc2api_account_id')
        if remote_id is None:
            yield lambda: None
            return
        path = f'/admin/runtime/accounts/{remote_id}/lease'
        owner = 'node-sync:' + job['job_id'] + ':' + str(account['id'])
        proof = job.setdefault('leases', {}).get(str(account['id']))
        install = job.get('tui_install') if allow_install_scope else None
        scope = {}
        if install:
            environment = next(item['environment'] for item in job['accounts'] if item['account']['id'] == account['id'])
            authorized = self._install_account_scope(job, account, environment)
            if authorized:
                scope['system_install'] = authorized
        snapshot = self.gateway._request('GET', path)
        if (job.get('phase') == 'draining' and snapshot.get('lease') and not snapshot.get('tui_pending')
                and self._finish_work_stop(account, job, snapshot['lease'])):
            snapshot = self.gateway._request('GET', path)
        if not scope and snapshot.get('tui_pending') is True:
            if proof and any(all(holder.get(key) == value for key, value in proof.items())
                             for holder in snapshot.get('holders', [])):
                self.gateway._request('POST', path, {'operation': 'release', **proof})
            raise NodeSynchronizationWait('原 V2 工具轮仍需在源节点收口')
        holders = snapshot.get('holders')
        if holders:
            if (proof is None or len(holders) != 1 or any(holders[0].get(key) != proof[key] for key in ('owner', 'generation'))
                    or snapshot.get('active') != 0):
                raise NodeSynchronizationWait('节点账号仍有API或原租约，等待原工作收口')
            self.gateway._request('POST', path, {'operation': 'release', **proof})
        try:
            snapshot = self.gateway._request('POST', path, {'operation': 'prepare', 'owner': owner})
        except Exception as error:
            cause = error.__cause__ if not isinstance(error, HTTPError) else error
            state = self._static_gateway_reconcile_state(account)
            if not (isinstance(cause, HTTPError) and cause.code == 503 and state is not None):
                raise
            remote = self.gateway._request('GET', f'/admin/accounts/{remote_id}/oauth-ownership')
            if not remote_matches_static_gateway_reconcile(state, remote):
                raise
            # 网关在 phase='reconcile' 下已关闭凭据门禁并拒绝 node-sync 租约；
            # 确认双端静态待重授权且网关完全空闲后，改由每次检查点复核静态对账与租约空闲。
            latest = self.gateway._request('GET', path)
            if not self._lease_snapshot_idle(latest):
                raise NodeSynchronizationWait('节点账号仍有API或原租约，等待原工作收口') from None

            def check_static_reconcile() -> None:
                if self.stopping.is_set():
                    raise NodeSynchronizationWait('节点服务正在关闭，原同步资料已保留')
                if self._static_gateway_reconcile_state(account) is None:
                    raise NodeSynchronizationWait('节点账号凭据状态已变化，等待原操作完成')
                current_snapshot = self.gateway._request('GET', path)
                if not self._lease_snapshot_idle(current_snapshot):
                    raise NodeSynchronizationWait('节点账号仍有API或原租约，等待原工作收口')

            yield check_static_reconcile
            return
        holders = snapshot.get('holders')
        if not isinstance(holders, list) or len(holders) != 1 or holders[0].get('owner') != owner:
            raise NodeSynchronizationWait('节点API排空尚未确认，继续等待')
        proof = {key: holders[0][key] for key in ('owner', 'generation')}
        job['leases'][str(account['id'])] = proof
        self._save(job)
        if snapshot.get('active') != 0 or snapshot.get('importing') != 0:
            raise NodeSynchronizationWait('节点API排空尚未确认，继续等待')
        try:
            self.gateway._request('POST', path, {'operation': 'claim', **proof, **scope})
        except Exception:
            latest = self.gateway._request('GET', path)
            if not scope and latest.get('tui_pending') is True and any(
                    all(holder.get(key) == value for key, value in proof.items())
                    for holder in latest.get('holders', [])):
                self.gateway._request('POST', path, {'operation': 'release', **proof})
                if job.get('leases', {}).get(str(account['id'])) == proof:
                    job['leases'].pop(str(account['id']), None)
                    self._save(job)
                raise NodeSynchronizationWait('原 V2 工具轮仍需在源节点收口') from None
            raise
        stopped, failed = threading.Event(), threading.Event()

        def heartbeat():
            while not stopped.wait(5):
                try:
                    current = self.gateway._request('POST', path, {'operation': 'heartbeat', **proof})
                    if not any(all(item.get(key) == value for key, value in proof.items()) for item in current.get('holders', [])):
                        failed.set()
                        return
                except Exception:
                    failed.set()
                    return

        def check():
            if failed.is_set() or self.stopping.is_set():
                raise NodeSynchronizationWait('节点维护租约已中断，原资料保留待核对')

        thread = threading.Thread(target=heartbeat, name='cluster-node-sync-lease', daemon=True)
        thread.start()
        body_exc = False
        try:
            yield check
        except BaseException:
            body_exc = True
            raise
        finally:
            stopped.set()
            thread.join(timeout=10)
            # 未确认停止的故障保留原租约；下次按原代次核对后收口。
            if not failed.is_set() and not thread.is_alive():
                self.gateway._request('POST', path, {'operation': 'release', **proof})
                # 仅在网关确认归还租约后才清除持久化证明，防止释放前崩溃遗留永久 503 租约。
                if job.get('leases', {}).get(str(account['id'])) == proof:
                    job['leases'].pop(str(account['id']), None)
                    self._save_job(job)
            elif not body_exc:
                # 心跳已失联或未按时收口，必须显式上报释放未确认，杜绝静默返回误记完成。
                raise NodeSynchronizationWait('节点维护租约心跳中断，释放未确认待补归还')

    def _save(self, job: dict) -> None:
        atomic_json(Path(job['journal']), job)

    def _save_job(self, job: dict) -> None:
        """在具备维护日志路径时原子保存作业状态，兼容内存单测字典。

        :param job: 当前维护作业字典。
        :return: None。
        """
        if job.get('journal'):
            self._save(job)

    def _release_residual_lease(self, path: str, proof: dict) -> None:
        """幂等补归还本作业遗留的网关维护租约（仅针对已恢复成功但上次释放未确认的账号，不重建容器）。

        :param path: 网关租约接口路径（``/admin/runtime/accounts/{id}/lease``）。
        :param proof: ``current.json`` 中持久化保存的 ``{'owner', 'generation'}`` 证明。
        :return: None。
        """
        if not isinstance(proof, dict) or not proof.get('owner') or 'generation' not in proof:
            return
        try:
            snapshot = self.gateway._request('GET', path)
        except Exception as error:
            cause = error.__cause__ if not isinstance(error, HTTPError) else error
            if isinstance(cause, HTTPError) and cause.code == 404:
                return
            raise
        holders = snapshot.get('holders') or ()
        current_lease = snapshot.get('lease')
        matches_holder = any(
            isinstance(holder, dict) and all(holder.get(key) == proof[key] for key in ('owner', 'generation'))
            for holder in holders
        )
        matches_lease = (
            isinstance(current_lease, dict)
            and all(current_lease.get(key) == proof[key] for key in ('owner', 'generation'))
        )
        if matches_holder or matches_lease:
            self.gateway._request('POST', path, {'operation': 'release', **proof})

    def _verify_leases_released_before_complete(self, job: dict) -> None:
        """写入 completed 前强制核对并尝试补归还残留租约，仍有残留时保持 restoring 拒绝虚报完成。

        :param job: 当前非平台全停维护作业字典。
        :return: None；存在无法确认归还的残留租约时抛出 ``NodeAccountRestorePartialError``。
        """
        if job.get('platform_operation'):
            return
        cc_by_key = {str(item['account']['id']): item for item in (job.get('accounts') or ())}
        for account_key, proof in list((job.get('leases') or {}).items()):
            item = cc_by_key.get(account_key)
            account = item['account'] if item else {}
            environment = item['environment'] if item else {}
            gateway_id = account.get('cc2api_account_id')
            released = False
            if gateway_id is not None:
                try:
                    self._release_residual_lease(f'/admin/runtime/accounts/{gateway_id}/lease', proof)
                    job['leases'].pop(account_key, None)
                    (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                    self._save_job(job)
                    released = True
                except Exception:
                    released = False
            if not released:
                job.setdefault('account_failures', {})[f'claude:{account_key}'] = {
                    'account_id': int(account.get('id') or account_key),
                    'kind': 'claude',
                    'name': str(account.get('name') or f'claude#{account_key}')[:80],
                    'environment_id': str(environment.get('environment_id') or ''),
                    'stage': 'restoring',
                    'code': 'lease_release_failed',
                    'reason': '账号已恢复但维护租约释放未确认，等待自动补归还',
                    'updated_at': time.time(),
                }
                self._save_job(job)
        agy_by_key = {str(item['account_id']): item for item in (job.get('agy_accounts') or ())}
        for account_key, proof in list((job.get('agy_leases') or {}).items()):
            item = agy_by_key.get(account_key)
            environment = item['environment'] if item else {}
            released = False
            try:
                self._release_residual_lease(f'/admin/runtime/accounts/{account_key}/lease', proof)
                job['agy_leases'].pop(account_key, None)
                (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                self._save_job(job)
                released = True
            except Exception:
                released = False
            if not released:
                job.setdefault('account_failures', {})[f'agy:{account_key}'] = {
                    'account_id': int(account_key),
                    'kind': 'agy',
                    'name': f'AGY #{account_key}',
                    'environment_id': str(environment.get('environment_id') or ''),
                    'stage': 'restoring',
                    'code': 'lease_release_failed',
                    'reason': '账号已恢复但维护租约释放未确认，等待自动补归还',
                    'updated_at': time.time(),
                }
                self._save_job(job)
        if (job.get('leases') or job.get('agy_leases') or job.get('account_failures')):
            failures = list((job.get('account_failures') or {}).values())
            total_count = len(job.get('accounts', [])) + len(job.get('agy_accounts', []))
            restored_count = (
                len(set(job.get('restored_accounts', [])))
                + len(set(job.get('agy_restored', [])) | set(job.get('agy_cleared', [])))
            )
            raise NodeAccountRestorePartialError(failures, restored_count, total_count)

    def _preload_node_cli(self, node, remote, row: dict, job: dict, prefetched, *,
                          maintenance: dict | None = None, activity: str | None = None) -> list[str]:
        """在进入 draining/fencing 之前于目标节点预下载并校验活跃 Claude 账号所需 CLI 版本。

        :param node: 远程 SSH 节点连接。
        :param remote: 远程节点 Docker 客户端。
        :param row: 当前节点中央记录。
        :param job: 本次节点同步作业字典（尚未落盘或尚未进入停机阶段）。
        :param prefetched: ``installer.prefetch_images`` 返回的 ``(account_release, control_img, account_img)``。
        :param maintenance: 可选平台全停维护证明。
        :param activity: 可选中央活动标识，供预下载期间让位于快切。
        :return: 本次实际新下载的 CLI 版本列表。
        """
        if prefetched is None or len(prefetched) < 3:
            return []
        account_attrs = getattr(prefetched[2], 'attrs', None) or {}
        labels = (account_attrs.get('Config') or {}).get('Labels') or {}
        if labels.get('vibebench.cli-install-version') != '2':
            return []
        account_image_id = account_attrs.get('Id')
        if not isinstance(account_image_id, str) or not account_image_id:
            return []
        connection = self.service.store.database()
        try:
            claude_rows = [dict(item) for item in connection.execute(
                "SELECT a.* FROM accounts a JOIN account_node_assignments b ON b.account_id=a.id "
                "JOIN account_environments e ON e.account_id=a.id "
                "WHERE b.node_id=? AND a.deleted_at IS NULL AND e.state='ready'",
                (row['id'],),
            )]
        finally:
            connection.close()
        if not claude_rows:
            return []
        versions: dict[str, str | None] = {'2.1.293': None}
        try:
            if labels.get('vibebench.tui-direct-protocol') == '1':
                if job['target_release'] == self.runtime.release_id:
                    direct_versions = dict(DIRECT_CLI_VERSIONS)
                else:
                    control_attrs = getattr(prefetched[1], 'attrs', None) or {}
                    control_id = getattr(prefetched[1], 'id', None) or control_attrs.get('Id')
                    direct_versions = (
                        inspect_control_direct_versions(remote, control_id, label_owner=job['job_id'])
                        if isinstance(control_id, str) and control_id else {}
                    )
                for ver, sha in direct_versions.items():
                    versions[ver] = sha
            if self.version is not None:
                for account in claude_rows:
                    effective = valid_cli_version(self.version(account))
                    if effective is not None and effective not in versions:
                        versions[effective] = DIRECT_CLI_VERSIONS.get(effective)
            config = json.loads(row['config_json'])

            def on_version(ver: str) -> None:
                self.status(row['id'], row['revision'], 'prefetching_cli',
                    current_release=job['old_release'], reason=f'正在预下载 CLI {ver}')

            with UPDATE_GATE.node_image_fetch(activity) if maintenance is None else nullcontext():
                return preload_cli_on_docker(
                    remote,
                    account_image_id,
                    config['data_root'],
                    versions,
                    label_owner=job['job_id'],
                    on_version=on_version,
                )
        except CliVersionPrepareError as error:
            raise NodeCliPreparationError(error.version, error.code, error.public_message()) from error

    def install(self, installer, node_id: int, revision: int, *, maintenance: dict | None = None, stage_only: bool = False,
                late_restore: bool = False, activity: str | None = None) -> dict:
        """自动识别同批、首次与需要换批的节点并执行原恢复流程。

        :param installer: 同批安装器。
        :param node_id: 原节点。
        :param revision: 冻结配置版本。
        :param activity: 原节点作业的中央活动，供预取期间释放占用。
        :return: 健康安装回执。
        """
        with self.slots:
            if (maintenance is not None
                    and (maintenance['operation_id'], maintenance['epoch']) in self.cancelled_platforms):
                raise NodeSynchronizationWait('平台取消已登记，原节点状态保持')
            previous = self.service.store.get(node_id)
            saved = json.loads(previous['preparation_json']) if previous['preparation_json'] else {}
            in_restoring = (saved.get('phase') in ('restoring', 'restoring_partial')
                or self.service._has_unfinished_maintenance(previous['node_key']))
            current_rel = ((saved.get('current_release') or saved.get('release')) if in_restoring
                else (saved.get('release') or saved.get('current_release')))
            self.status(node_id, revision, 'checking', current_release=current_rel)
            row = self.service.store.get(node_id)
            node = self.service.connection(node_id)
            remote = self.service.docker(node_id)
            name = node_container_name(self.runtime.deployment, row['node_key'])
            try:
                control = remote.containers.get(name)
            except NotFound:
                control = None
            directory = node.private / 'maintenance'
            private_directory(directory)
            journal = directory / 'current.json'
            job = json.loads(journal.read_text()) if journal.exists() else None
            if job and job.get('phase') in ('completed', 'rolled_back', 'platform_restored'):
                job = None
            if job and job.get('phase') == 'rolling_back_control':
                self._rollback_control(remote, node, name, job)
                raise NodeSynchronizationWait('原组件已恢复，正在等待重试本次同步')
            handoff = None
            carried = {}
            if (job and job.get('phase') in ('restoring', 'rolling') and job.get('target_release') != installer.release
                    and maintenance is None and not stage_only and not job.get('platform_operation')
                    and self._prior_control_matches(node, name, row, control, job)):
                if job['phase'] == 'rolling':
                    self._finish_rolling(node_id, revision, row, node, name, job, carried=carried)
                    if carried:
                        handoff = job
                else:
                    self._finish_restoring_job(remote, node, name, control, job)
                job = None
            if control is None or control.labels.get('vibebench.release') == installer.release:
                if job is None and not stage_only:
                    return installer.prepare(node_id, revision)
            new_job = job is None
            if new_job:
                control.reload()
                expected = {'vibebench.product': 'v3', 'vibebench.deployment': self.runtime.deployment,
                    'vibebench.cluster-node': row['node_key'], 'vibebench.role': 'node-control'}
                mounts = [value for value in control.attrs.get('Mounts', []) if value.get('Destination') == '/data']
                config = json.loads(row['config_json'])
                if (any(control.labels.get(key) != value for key, value in expected.items()) or len(mounts) != 1
                        or mounts[0].get('Source') != config['data_root'] or mounts[0].get('RW') is not True):
                    raise ValueError('原节点控制组件归属或数据挂载需要核对')
                job = {'job_id': uuid.uuid4().hex, 'node_id': node_id, 'node_key': row['node_key'],
                    'config_sha256': hashlib.sha256(row['config_json'].encode()).hexdigest(), 'revision': revision,
                    'target_release': installer.release, 'old_release': control.labels['vibebench.release'],
                    'old_container': control.id, 'old_image': control.attrs['Image'], 'old_running': control.status == 'running',
                    'phase': 'draining', 'journal': str(journal), 'fences': {}, 'accounts': [],
                    'agy_fences': {}, 'agy_accounts': [], 'late_restore': late_restore,
                    'data_policy': 'in_place',
                    'preparation_before': saved.get('original_preparation') or saved}
                old_env = dict(value.split('=', 1) for value in control.attrs.get('Config', {}).get('Env', []) if '=' in value)
                job['old_account_release'] = old_env.get('V3_ACCOUNT_RELEASE') or job['old_release']
                job['old_account_reference'] = old_env.get('V3_ACCOUNT_IMAGE')
                if handoff:
                    job['carried_origins'] = carried
                    job['previous_rolling'] = handoff['job_id']
                    job['previous_rollouts'] = [*handoff.get('previous_rollouts', []), handoff['target_release']]
                    if handoff.get('tui_kernel'):
                        job['pending_kernel'] = handoff['tui_kernel']
                if maintenance is not None:
                    job.update(platform_operation=maintenance['operation_id'], platform_epoch=maintenance['epoch'])
                job['backup_epoch'] = uuid.UUID(job['platform_epoch']).hex if job.get('platform_epoch') else job['job_id']
            if (job['node_key'] != row['node_key'] or job['target_release'] != installer.release
                    or job['config_sha256'] != hashlib.sha256(row['config_json'].encode()).hexdigest()):
                raise ValueError('原节点维护目标或配置已变化，请核对原任务')
            if job.get('platform_operation'):
                self._check_platform(job)
            elif maintenance is None:
                record = tui_install_record(self.runtime)
                planned = tui_install_node(record, row) if record else None
                approved = (planned and planned['release'] == job['old_release']
                    and installer.release == record['control_release']
                    and (job['old_release'] != record['control_release']
                        or job['old_account_release'] != record['account_release']))
                scope = {key: record[key] for key in ('operation_id', 'epoch')} if approved else None
                if job.get('tui_install') and job['tui_install'] != scope:
                    raise NodeSynchronizationWait('节点的系统安装归属已变化')
                if scope:
                    job['tui_install'] = scope
                    job['tui_install_environments'] = planned['environments']
            prefetched = None
            if job['phase'] in ('draining', 'fenced', 'backed_up', 'switching', 'switching_control'):
                self.status(node_id, revision, 'prefetching', current_release=job['old_release'],
                    account_release=job.get('old_account_release'))
                # 平台已阻断时沿原维护证明预取，普通预取仍可让位于中央切换。
                with UPDATE_GATE.node_image_fetch(activity) if maintenance is None else nullcontext():
                    prefetched = installer.prefetch_images(node, record=track_node_image_writes(node, row))
                self._prepare_tui_kernel(node, remote, row, job, prefetched[2].attrs)
                if job['phase'] == 'draining':
                    # 在获取租约、隔离及停止任何账号之前完成节点 CLI 预下载与完整性校验，失败零停服。
                    self._preload_node_cli(node, remote, row, job, prefetched, maintenance=maintenance, activity=activity)
                if job.get('platform_operation'):
                    self._check_platform(job)
            if new_job:
                # 两类镜像核验前尚无需回退，避免预取失败后重启健康旧组件。
                if handoff:
                    if not self._should_roll_remote(control, job, prefetched, maintenance=maintenance, stage_only=stage_only):
                        raise NodeSynchronizationWait('目标控制组件需要支持逐号滚动才能接管原账号')
                if journal.exists():
                    previous_job = json.loads(journal.read_text())
                    if handoff:
                        previous_job['superseded_by'] = job['job_id']
                    atomic_json(directory / (previous_job['job_id'] + '.json'), previous_job)
                atomic_json(directory / (job['job_id'] + '-container.json'), control.attrs)
                if not handoff:
                    self._save(job)
            elif prefetched is not None and (job.get('tui_kernel') or job.get('tui_install')):
                self._save(job)
            # 当目标控制镜像声明 vibebench.remote-node-rolling="1" 且为非停服普通同步时，
            # 走零停机热换 node-control + 刷新 v3-network-guard + 逐号滚动路径，绝不整节点全停 API 账号。
            if self._should_roll_remote(control, job, prefetched, maintenance=maintenance, stage_only=stage_only):
                return self._install_rolling(
                    installer, node_id, revision, row, node, remote, name, control, job, prefetched
                )
            lease_stacks: dict[tuple[str, str], tuple[ExitStack, Callable[[], None]]] = {}

            def acquire_lease(kind: str, account_key: str, context_manager) -> Callable[[], None]:
                stack = ExitStack()
                try:
                    check = stack.enter_context(context_manager)
                except BaseException:
                    stack.close()
                    raise
                lease_stacks[(kind, account_key)] = (stack, check)
                return check

            def release_lease(kind: str, account_key: str) -> None:
                entry = lease_stacks.pop((kind, account_key), None)
                if entry is not None:
                    entry[0].close()

            def check_all_leases() -> None:
                for _, check in list(lease_stacks.values()):
                    check()

            try:
                if job['phase'] == 'draining':
                    self.status(node_id, revision, 'draining', current_release=job['old_release'])
                    if job.get('tui_install'):
                        self.service.transports.cancel_install_inference(node_id, job['old_account_release'])
                    accounts = self._rows(node_id)
                    agy_accounts = self._agy_rows(node_id)
                    job['accounts'] = accounts
                    job['agy_accounts'] = agy_accounts
                    job.setdefault('agy_fences', {})
                    self._save(job)
                    for item in accounts:
                        acquire_lease('claude', str(item['account']['id']), self._lease(item['account'], job))
                    for item in agy_accounts:
                        acquire_lease('agy', str(item['account_id']), self._agy_lease(item, job))
                    gate_frozen = bool(job.get('tui_install_gate') and not job['tui_install_gate'].get('released'))
                    if not gate_frozen:
                        for item in agy_accounts:
                            environment = item['environment']
                            if environment['generation'] == 0:
                                continue
                            location = AgyLocation(node_key=row['node_key'], account_id=item['account_id'],
                                environment_id=environment['environment_id'],
                                assignment_revision=item['assignment_revision'],
                                generation=environment['generation']).model_dump()
                            state = node.agy_environment(name, location, 'agy-capacity-state')
                            if state.get('receipt') is not None:
                                raise NodeSynchronizationWait('节点 AGY 容量调整尚未收口，等待原操作完成')
                    install_gate = None
                    if job.get('tui_install'):
                        install_gate = self._install_gate(node, job['old_container'], job, 'freeze')
                    for item in accounts:
                        account, environment = item['account'], item['environment']
                        if environment['generation'] == 0 or environment['state'] == 'retired' or account.get('deleted_at') is not None:
                            continue
                        if str(account['id']) not in job.get('cli_identities', {}):
                            if self.version is None:
                                raise ValueError('节点维护缺少原CLI身份核验配置')
                            version = self.version(account)
                            identity = self._cli_identity(node, name, environment, version)
                            job.setdefault('cli_identities', {})[str(account['id'])] = {'version': version, 'identity': identity}
                            self._save(job)
                        scope = EnvironmentFence(operation_id=job['job_id'], node_key=row['node_key'], account_id=account['id'],
                            environment_id=environment['environment_id'], assignment_revision=account['assignment_revision'],
                            generation=environment['generation'])
                        check_all_leases()
                        try:
                            if install_gate:
                                receipt = node.fence_environment_for_install(job['old_container'], scope.model_dump(),
                                    install_gate, stop_tui=bool(self._install_account_scope(job, account, environment)))
                            else:
                                receipt = node.fence_environment(name, scope.model_dump())
                        except MigrationFailure as error:
                            if error.code == 'busy':
                                raise NodeSynchronizationWait('节点仍有实际工作或凭据维护，等待原操作完成') from None
                            raise
                        if (receipt.get('phase') != 'fenced' or receipt.get('operation_id') != job['job_id']
                                or job.get('tui_install') and any(
                                    receipt.get(key) != value for key, value in scope.model_dump().items())):
                            raise NodeSynchronizationWait('节点原角色实际停止回执需要核对')
                        job['fences'][str(account['id'])] = scope.model_dump()
                        self._save(job)
                    for item in agy_accounts:
                        account_id, environment = item['account_id'], item['environment']
                        if environment['generation'] == 0:
                            continue
                        scope = EnvironmentFence(operation_id=job['job_id'], node_key=row['node_key'],
                            account_id=account_id, environment_id=environment['environment_id'],
                            assignment_revision=item['assignment_revision'], generation=environment['generation'])
                        check_all_leases()
                        try:
                            if install_gate:
                                receipt = node.fence_agy_environment_for_install(job['old_container'], scope.model_dump(), install_gate)
                            else:
                                receipt = node.agy_environment(name, scope.model_dump(), 'agy-fence')
                        except MigrationFailure as error:
                            if error.code == 'busy':
                                raise NodeSynchronizationWait('节点 AGY 账号仍有实际活动，等待原请求完成') from None
                            raise
                        if (receipt.get('phase') != 'fenced' or receipt.get('operation_id') != job['job_id']
                                or any(receipt.get(key) != value for key, value in scope.model_dump().items())):
                            raise NodeSynchronizationWait('节点 AGY 原角色实际停止回执需要核对')
                        job['agy_fences'][str(account_id)] = scope.model_dump()
                        self._save(job)
                    job['phase'] = 'fenced'
                    self._save(job)
                if not lease_stacks:
                    retrying_restore = job['phase'] == 'restoring'
                    restored_cc = set(job.get('restored_accounts', ())) if retrying_restore else set()
                    restored_agy = (set(job.get('agy_restored', ())) | set(job.get('agy_cleared', ()))) if retrying_restore else set()
                    for item in job['accounts']:
                        account = item['account']
                        account_key = str(account['id'])
                        if account_key in restored_cc:
                            # 已恢复账号不重申租约不打扰在线接单；仅补归还上次崩溃/失败遗留的同作业租约。
                            if not job.get('platform_operation') and account.get('cc2api_account_id') is not None:
                                residual = (job.get('leases') or {}).get(account_key)
                                if residual is not None:
                                    self._release_residual_lease(
                                        f"/admin/runtime/accounts/{account['cc2api_account_id']}/lease", residual)
                                    job['leases'].pop(account_key, None)
                                    (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                                    self._save(job)
                            continue
                        acquire_lease('claude', account_key, self._lease(account, job))
                    for item in job.get('agy_accounts', []):
                        account_key = str(item['account_id'])
                        if account_key in restored_agy:
                            if not job.get('platform_operation'):
                                residual = (job.get('agy_leases') or {}).get(account_key)
                                if residual is not None:
                                    self._release_residual_lease(
                                        f"/admin/runtime/accounts/{item['account_id']}/lease", residual)
                                    job['agy_leases'].pop(account_key, None)
                                    (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                                    self._save(job)
                            continue
                        acquire_lease('agy', account_key, self._agy_lease(item, job))
                check_all_leases()
                if job['phase'] != 'restoring':
                    self.status(node_id, revision, 'stopping', current_release=job['old_release'])
                if job['phase'] == 'fenced':
                    labels = {'vibebench.product': 'v3', 'vibebench.deployment': self.runtime.deployment,
                        'vibebench.cluster-node': row['node_key']}
                    containers = remote.containers.list(all=True, filters={'label': [key + '=' + value for key, value in labels.items()]})
                    programs = remote.containers.list(filters={'label': ['vibebench.project-verifier=native', 'vibebench.node-key=' + row['node_key']]})
                    if programs:
                        raise NodeSynchronizationWait('节点仍有独立验收容器，等待原验收完成')
                    known = ({item['environment']['environment_id'] for item in job['accounts']}
                        | {item['environment']['environment_id'] for item in job.get('agy_accounts', [])})
                    fenced = ({item['environment']['environment_id'] for item in job['accounts']
                        if str(item['account']['id']) in job['fences']}
                        | {item['environment']['environment_id'] for item in job.get('agy_accounts', [])
                            if str(item['account_id']) in job.get('agy_fences', {})})
                    deleted = {item['environment']['environment_id'] for item in job['accounts']
                        if item['account'].get('deleted_at') is not None}
                    historical = {}
                    for container in containers:
                        env_id = container.labels.get('vibebench.environment')
                        if env_id and (env_id not in known or env_id in deleted):
                            historical.setdefault(env_id, []).append(container)
                    removed = {env_id for env_id, group in historical.items()
                        if self._cleanup_deleted_draft_roles(node_id, row['node_key'], env_id, group)}
                    containers = [c for c in containers if c.labels.get('vibebench.environment') not in removed]
                    for container in containers:
                        if container.id != job['old_container'] and container.labels.get('vibebench.environment') not in known:
                            container.reload()
                            environment_id = container.labels.get('vibebench.environment')
                            if (container.attrs.get('State', {}).get('Running') is not False
                                    or container.attrs.get('State', {}).get('Pid') != 0
                                    or not self._historical_environment(node, name, node_id, environment_id)):
                                raise NodeSynchronizationWait('节点存在未核对归属的运行角色，请先对账')
                            known.add(environment_id)
                            job.setdefault('historical_environments', []).append(environment_id)
                            self._save(job)
                        if container.id != job['old_container'] and container.labels.get('vibebench.environment') not in fenced:
                            container.reload()
                            if container.attrs.get('State', {}).get('Running') is not False or container.attrs.get('State', {}).get('Pid') != 0:
                                raise NodeSynchronizationWait('历史环境仍有实际角色，等待原退休操作完成')
                    for container in sorted(containers, key=lambda item: item.id == job['old_container']):
                        container.stop(timeout=5)
                        container.reload()
                        if container.attrs.get('State', {}).get('Running') is not False or container.attrs.get('State', {}).get('Pid') != 0:
                            raise NodeSynchronizationWait('节点角色停止尚未确认')
                    # 旧版本中断时可能留下独立复制进程，先按原作业停止，避免继续占盘。
                    try:
                        helper = remote.containers.get('flower-node-backup-' + job['job_id'][:24])
                    except NotFound:
                        helper = None
                    if helper is not None:
                        helper.reload()
                        if (helper.labels.get('flower.maintenance.job') != job['job_id']
                                or helper.attrs['Image'] != job['old_image']):
                            raise ValueError('节点原备份进程归属不一致')
                        helper.stop(timeout=5)
                        helper.reload()
                        if helper.attrs.get('State', {}).get('Running') is not False or helper.attrs.get('State', {}).get('Pid') != 0:
                            raise NodeSynchronizationWait('节点原备份进程尚未确认停止')
                        helper.remove()
                    job['data_policy'] = 'in_place'
                    if stage_only:
                        # 回退的控制镜像可能早于自动激活协议，先收口已排空节点的内核。
                        self._apply_tui_kernel(node, job)
                    # backed_up沿用已安装宿主的排空完成回执；原地模式只保留小型作业日志。
                    job['phase'] = 'backed_up'
                    self._save(job)
                check_all_leases()
                if self.stopping.is_set():
                    raise NodeSynchronizationWait('节点服务正在关闭，原同步资料已保留')
                if stage_only:
                    if job['phase'] != 'backed_up':
                        raise ValueError('节点平台停止阶段尚未完成')
                    return {'state': 'preparing', 'phase': 'waiting_for_platform',
                        'current_release': job['old_release'], 'target_release': installer.release}
                if job['phase'] == 'backed_up':
                    original = remote.containers.get(job['old_container'])
                    original.rename(name + '-previous-' + job['job_id'][:8])
                    job['phase'] = 'switching'
                    self._save(job)
                if job['phase'] != 'restoring':
                    self.status(node_id, revision, 'switching', current_release=job['old_release'])
                else:
                    self.status(node_id, revision, 'restoring', current_release=installer.release)
                try:
                    if job['phase'] == 'switching':
                        self._apply_tui_kernel(node, job)
                    if prefetched is None:
                        result = installer.prepare(node_id, revision)
                    else:
                        result = installer.prepare(node_id, revision, prefetched=prefetched)
                except Exception:
                    # 已进入 restoring 后新控制容器与部分账号可能已推进代次，瞬态故障保留新现场供重试收口。
                    if job['phase'] != 'restoring':
                        self._rollback_control(
                            remote, node, name, job,
                            release_lease=None if job.get('platform_operation') else release_lease,
                        )
                    raise
                self.status(node_id, revision, 'restoring', current_release=installer.release)
                # 控制镜像和账号镜像可以属于不同发行，使用安装器实际核验的账号批次。
                job['target_account_release'] = result['account_release']
                job['phase'] = 'restoring'
                self._save(job)
                if job.get('tui_install_gate'):
                    self._install_gate(node, result['container_id'], job, 'release')
                self._restore_accounts(
                    node,
                    name,
                    job,
                    lease_checks={key: value[1] for key, value in lease_stacks.items()},
                    release_lease=None if job.get('platform_operation') else release_lease,
                )
                self._verify_leases_released_before_complete(job)
                try:
                    remote.containers.get(job['old_container']).remove()
                except NotFound:
                    pass
                job['account_failures'] = {}
                job['phase'] = 'completed'
                self._save(job)
                notify_remote_node_completed(self.runtime.deployment, row['node_key'], installer.release)
                return {**result, 'phase': 'ready', 'current_release': installer.release, 'target_release': installer.release}
            finally:
                for key in list(lease_stacks):
                    entry = lease_stacks.pop(key, None)
                    if entry is not None:
                        try:
                            entry[0].close()
                        except Exception:
                            # 释放失败时持久化租约证明保留在 job 中，下轮重试通过 _release_residual_lease 补归还。
                            pass

    def _should_roll_remote(self, control, job: dict, prefetched, *, maintenance: dict | None,
                            stage_only: bool) -> bool:
        """判断是否进入远端节点零停机滚动更新路径（热换 node-control + 逐号滚动）。
        @param control 当前控制容器或空。@param job 节点维护日志。@param prefetched 预取结果。
        @param maintenance 平台停机维护参数。@param stage_only 是否仅停机暂存。
        @return 满足热换与逐号滚动条件时返回 True。
        """
        if maintenance is not None or stage_only or job.get('platform_operation'):
            return False
        if job.get('rolling_mode') is True:
            return True
        if control is None or control.status != 'running' or job.get('phase') != 'draining' or prefetched is None:
            return False
        control_labels = (prefetched[1].attrs.get('Config') or {}).get('Labels') or {}
        return control_labels.get('vibebench.remote-node-rolling') == '1'

    def _node_account_rebuild_needed(self, remote, job: dict, prefetched) -> bool:
        """基于账号镜像 ID 与内容摘要判断是否需要重建远端账号容器；相同镜像内容时跳过全部账号重建。
        @param remote 远端 Docker 客户端。@param job 当前维护日志。@param prefetched 预取结果元组。
        @return 需要重建账号容器时为 True。
        """
        if prefetched is None:
            return True
        target_account_release, _, target_account_image = prefetched
        old_ref = job.get('old_account_reference')
        old_rel = job.get('old_account_release')
        if not old_ref:
            return True
        try:
            old_image = remote.images.get(old_ref)
        except Exception:
            return True
        if old_image.id == target_account_image.id:
            return False
        old_labels = (old_image.attrs.get('Config') or {}).get('Labels') or {}
        new_labels = (target_account_image.attrs.get('Config') or {}).get('Labels') or {}
        old_sha = old_labels.get('vibebench.account-content-sha256')
        new_sha = new_labels.get('vibebench.account-content-sha256')
        if old_sha and new_sha and old_sha == new_sha:
            return False
        if old_rel == target_account_release:
            return image_config_digest(remote, old_image.id) != image_config_digest(remote, target_account_image.id)
        return True

    def _control_network_managers(self, remote, node_key: str, control_container) -> list[str]:
        """计算远端节点隔离网络允许管理端访问的 IP 集合（网桥网关 + node-control 容器 IP）。
        @param remote 远端 Docker 客户端。@param node_key 节点键。@param control_container 目标控制容器。
        @return 排序去重后的管理 IP 列表。
        """
        network_name = node_network_name(self.runtime.deployment, node_key)
        managers: set[str] = set()
        network = remote.networks.get(network_name)
        for cfg in (network.attrs.get('IPAM') or {}).get('Config') or ():
            gw = cfg.get('Gateway')
            if isinstance(gw, str) and gw:
                managers.add(str(ipaddress.ip_address(gw)))
        control_container.reload()
        net_info = (control_container.attrs.get('NetworkSettings') or {}).get('Networks') or {}
        ctrl_ip = (net_info.get(network_name) or {}).get('IPAddress')
        if isinstance(ctrl_ip, str) and ctrl_ip:
            managers.add(str(ipaddress.ip_address(ctrl_ip)))
        return sorted(managers)

    def _refresh_remote_network_guards(self, remote, node_key: str, managers: list[str]) -> None:
        """热换 node-control 后立即原子刷新所有运行中远端 account-network 容器的 v3-network-guard 白名单。
        @param remote 远端 Docker 客户端。@param node_key 节点键。@param managers 新的管理端 IP 白名单。
        @return 无。
        """
        if not managers:
            return
        containers = remote.containers.list(filters={'label': [
            'vibebench.product=v3',
            f'vibebench.deployment={self.runtime.deployment}',
            f'vibebench.cluster-node={node_key}',
            'vibebench.role=account-network',
        ]})
        encoded = json.dumps(sorted(set(managers)))
        for container in containers:
            container.reload()
            if container.status != 'running':
                continue
            result = container.exec_run(
                ['python3', '/usr/local/bin/v3-network-guard'],
                environment={'V3_MANAGEMENT_ADDRESSES': encoded},
            )
            if getattr(result, 'exit_code', 0) != 0:
                raise ValueError(f'刷新远端网络隔离白名单失败: {container.name}')

    def _stage_remote_node_rollout(self, node, remote, row: dict, job: dict,
                                   target_release: str, target_account_release: str, target_image_id: str) -> None:
        """在热换 node-control 前写入与本机完全同格式的标准 account-rollout 文件，复用节点既有核验链。
        @param node 远端 SSH 连接。@param remote 远端 Docker 客户端。@param row 节点记录。
        @param job 维护日志。@param target_release 目标控制批次。@param target_account_release 目标账号批次。
        @param target_image_id 目标账号镜像 ID。@return 无。
        """
        config = json.loads(row['config_json'])
        gate_dir = str(Path(config['data_root']) / 'system-update-gate')
        rollout_file = str(Path(gate_dir) / f'account-rollout-{target_release}.json')
        envs: dict[str, dict] = {}
        containers = remote.containers.list(all=True, filters={'label': [
            'vibebench.product=v3',
            f'vibebench.deployment={self.runtime.deployment}',
            f'vibebench.cluster-node={row["node_key"]}',
        ]})
        label_to_role = {label: short for short, label in ROLE_LABELS.items()}
        by_env: dict[str, dict[str, dict]] = {}
        for container in containers:
            env_id = container.labels.get('vibebench.environment')
            role_label = container.labels.get('vibebench.role')
            short = label_to_role.get(role_label)
            if env_id and short:
                if env_id in job.get('carried_origins', {}) and short in by_env.get(env_id, {}):
                    raise NodeSynchronizationWait('原滚动账号存在重复角色，等待节点核对')
                by_env.setdefault(env_id, {})[short] = {
                    'id': container.id,
                    'image_id': container.attrs.get('Image'),
                    'release': container.labels.get('vibebench.release'),
                    'status': container.status,
                }
        carried = job.get('carried_origins', {})
        stopped = set()
        for item in [*job.get('accounts', []), *job.get('agy_accounts', [])]:
            account = item.get('account', {})
            env = item['environment']
            env_id = env['environment_id']
            role_map = by_env.get(env_id) or {}
            source = carried.get(env_id)
            gateway_id = account.get('cc2api_account_id', item.get('account_id'))
            if source:
                if (env['generation'] < source['generation'] or source['account_id'] != account.get('id')
                        or source['gateway_account_id'] != gateway_id
                        or source['revision'] != (account or item)['assignment_revision']):
                    raise NodeSynchronizationWait('原滚动账号的归属、代次或运行角色已变化')
                if env['state'] == 'stopped':
                    # 停机和重建后尚未唤醒均无需签发运行授权。保留接管范围，让原停机清理分支核对旧角色。
                    if (any(role_map.get(role, {}).get('id') != env.get(column) for role, column in ROLE_COLUMNS.items())
                            or any(role['status'] not in ('exited', 'dead', 'created') for role in role_map.values())):
                        raise NodeSynchronizationWait('原滚动账号的停止回执与实际角色不一致')
                    stopped.add(env_id)
                    continue
                # 等待时账号可能已独立重建。只认可同归属、代次增长且三个实际角色都已换到上批目标镜像。
                advanced = env['generation'] > source['generation']
                expected = job['old_account_release'] if advanced else source['release']
                if (env['state'] != 'ready' or set(role_map) != set(ROLE_COLUMNS)
                        or any((not advanced and source['roles'][role] != env.get(column))
                               or role_map[role]['id'] != env.get(column)
                               or role_map[role]['release'] != expected or role_map[role]['status'] != 'running'
                               or role_map[role]['image_id'] != role_map['sender']['image_id']
                               for role, column in ROLE_COLUMNS.items())):
                    raise NodeSynchronizationWait('原滚动账号的归属、代次或运行角色已变化')
                if advanced:
                    if role_map['sender']['image_id'] != remote.images.get(job['old_account_reference']).id:
                        raise NodeSynchronizationWait('账号换代后的镜像与上批目标不符')
                    del carried[env_id]
                    source = None
            if set(role_map) == {'cli', 'network', 'sender'} and env.get('generation', 0) > 0:
                image_id = role_map['sender']['image_id']
                rel = role_map['sender']['release'] or job['old_account_release']
                envs[env_id] = {
                    'account_id': account.get('id'),
                    'gateway_account_id': gateway_id,
                    'generation': env['generation'],
                    'origin': {
                        'schema_version': 1,
                        'environment_id': env_id,
                        'release': rel,
                        'reference': source['reference'] if source else job.get('old_account_reference') or '',
                        'image_id': image_id,
                        'protocol': 1,
                    },
                    'roles': {r: role_map[r]['id'] for r in ('cli', 'network', 'sender')},
                }
        if not carried.keys() <= envs.keys() | stopped:
            raise NodeSynchronizationWait('原滚动账号的运行环境需要核对')
        record = build_node_rollout_record(
            self.runtime.deployment,
            job['job_id'],
            job['backup_epoch'],
            target_release,
            target_account_release,
            target_image_id,
            envs,
        )
        script = (
            'import os, sys; from pathlib import Path; '
            'target = Path(sys.argv[1]); target.parent.mkdir(parents=True, exist_ok=True, mode=0o700); '
            'os.chmod(target.parent, 0o700); tmp = target.with_suffix(".tmp"); '
            'data = sys.stdin.buffer.read(); fd = os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_TRUNC, 0o600); '
            'os.write(fd, data); os.fsync(fd); os.close(fd); os.replace(tmp, target)'
        )
        node._command(
            shlex.join(['python3', '-c', script, rollout_file]),
            data=json.dumps(record, separators=(',', ':')).encode('utf-8'),
            timeout=15,
            maximum_output=1024,
        )

    def _clear_remote_node_rollout(self, node, row: dict, target_release: str) -> None:
        """远端节点全部账号滚动收口后清理节点侧临时 account-rollout 文件。@return 无。"""
        config = json.loads(row['config_json'])
        rollout_file = str(Path(config['data_root']) / 'system-update-gate' / f'account-rollout-{target_release}.json')
        try:
            node._command(shlex.join(['rm', '-f', rollout_file]), timeout=10, maximum_output=256)
        except Exception:
            pass

    def _account_busy_for_rolling(self, gateway_account_id: int) -> bool:
        """非阻塞查询账号当前是否在网关处于活跃/等待/持租或有未收口回执态，供单号滚动跳过忙碌号。
        @param gateway_account_id 网关账号 ID。@return 忙碌或有活跃回执待收口时为 True。
        """
        try:
            snapshot = self.gateway._request('GET', f'/admin/runtime/accounts/{gateway_account_id}/lease')
        except Exception:
            return False
        return bool(
            snapshot.get('active')
            or snapshot.get('waiting')
            or snapshot.get('lease')
            or snapshot.get('tui_pending')
            or snapshot.get('agy_pending')
        )

    def _compensate_rolling_residual_lease(
        self,
        job: dict,
        *,
        kind: str,
        account_key: str,
        account_id: int,
        gateway_id: int | None,
        name: str,
        environment_id: str,
    ) -> None:
        """对滚动中已恢复账号补归还上次释放失败遗留的网关租约，避免外层提前抛错导致永久卡死。

        :param job: 当前节点滚动维护作业。
        :param kind: 账号类型（``agy`` 或 ``claude``）。
        :param account_key: 作业内账号字符串键。
        :param account_id: 记录失败时使用的账号数字标识。
        :param gateway_id: 对应网关账号 ID。
        :param name: 展示用账号名称。
        :param environment_id: 环境标识。
        :return: None。
        """
        lease_bucket = 'agy_leases' if kind == 'agy' else 'leases'
        residual = (job.get(lease_bucket) or {}).get(account_key)
        if residual is None or gateway_id is None or job.get('platform_operation'):
            return
        try:
            self._release_residual_lease(f'/admin/runtime/accounts/{gateway_id}/lease', residual)
            job[lease_bucket].pop(account_key, None)
            (job.get('account_failures') or {}).pop(f'{kind}:{account_key}', None)
            self._save(job)
        except Exception:
            job.setdefault('account_failures', {})[f'{kind}:{account_key}'] = {
                'account_id': int(account_id),
                'kind': kind,
                'name': str(name)[:80],
                'environment_id': str(environment_id),
                'stage': 'rolling',
                'code': 'lease_release_failed',
                'reason': '账号已恢复但维护租约释放未确认，等待自动补归还',
                'updated_at': time.time(),
            }
            self._save(job)

    def _install_rolling(self, installer, node_id: int, revision: int, row: dict, node, remote,
                         name: str, control, job: dict, prefetched) -> dict:
        """远端节点零停机滚动升级：先热换 node-control 并刷新 v3-network-guard（不停止 API 账号），
        再按需单账号顺序滚动（跳过忙碌号，失败隔离），最后统一激活 TUI 内核并通知宿主移除 remote_nodes。
        """
        job['rolling_mode'] = True
        job.setdefault('rolling_started_at', time.time())
        if not job.get('accounts') and job['phase'] == 'draining':
            job['accounts'] = self._rows(node_id, allow_api_streams=True)
        if not job.get('agy_accounts') and job['phase'] == 'draining':
            job['agy_accounts'] = self._agy_rows(node_id, allow_api_streams=True)
        if 'rebuild_needed' not in job:
            job['rebuild_needed'] = self._node_account_rebuild_needed(remote, job, prefetched)
            if job.get('carried_origins') and not job['rebuild_needed']:
                # 本次仅换控制镜像，之前已恢复的账号继续使用现有角色。
                job['rebuild_needed'] = True
                job['carry_only'] = True
        # 原任务保持权威直到新批次核验完实际角色，并将 switching_control 原子落盘。
        if not job.get('previous_rolling'):
            self._save(job)

        # 1. 热换 node-control（不断 API 账号容器，仅拦截活跃 CLI/verifier/migration）
        if job['phase'] in ('draining', 'switching_control'):
            # 重入前向恢复检查：若旧控制容器已被删除而目标新控制容器已健康运行，直接推进至 rolling，
            # 绝不误进入异常回滚删除唯一的健康控制实例。
            already_switched_result = None
            if job['phase'] == 'switching_control':
                try:
                    remote.containers.get(job['old_container'])
                    old_exists = True
                except NotFound:
                    old_exists = False
                if not old_exists:
                    existing_new = remote.containers.get(name)
                    existing_new.reload()
                    new_labels = (existing_new.attrs.get('Config') or {}).get('Labels') or {}
                    if existing_new.status == 'running' and new_labels.get('vibebench.release') == installer.release:
                        node.agent_health(name)
                        new_managers = self._control_network_managers(remote, row['node_key'], existing_new)
                        self._refresh_remote_network_guards(remote, row['node_key'], new_managers)
                        env_map = dict(v.split('=', 1) for v in (existing_new.attrs.get('Config') or {}).get('Env', []) if '=' in v)
                        already_switched_result = {
                            'state': 'prepared',
                            'release': installer.release,
                            'account_release': env_map.get('V3_ACCOUNT_RELEASE') or installer.account_release,
                            'container_id': existing_new.id,
                        }
            if already_switched_result is not None:
                job['target_account_release'] = already_switched_result['account_release']
                job['control_result'] = already_switched_result
                job['phase'] = 'rolling'
                self._save(job)
                self.status(node_id, revision, 'rolling', current_release=installer.release)
            else:
                programs = remote.containers.list(filters={
                    'label': ['vibebench.project-verifier=native', 'vibebench.node-key=' + row['node_key']]
                })
                if programs:
                    raise NodeSynchronizationWait('节点仍有独立验收容器，等待原验收完成后热换控制容器')
                target_account_release = prefetched[0] if prefetched else installer.account_release
                target_account_image_id = prefetched[2].id if prefetched else ''
                self._stage_remote_node_rollout(
                    node, remote, row, job, installer.release, target_account_release, target_account_image_id
                )
                old_managers = self._control_network_managers(remote, row['node_key'], control) if control is not None else []
                job['phase'] = 'switching_control'
                self._save(job)
                self.status(node_id, revision, 'switching_control', current_release=job['old_release'])
                renamed_name = name + '-previous-' + job['job_id'][:8]
                try:
                    original = remote.containers.get(job['old_container'])
                    original.reload()
                    if original.status == 'running':
                        original.stop(timeout=5)
                    if original.name == name:
                        original.rename(renamed_name)
                    if prefetched is None:
                        result = installer.prepare(node_id, revision, allow_running_accounts=True)
                    else:
                        result = installer.prepare(node_id, revision, prefetched=prefetched, allow_running_accounts=True)
                    new_control = remote.containers.get(name)
                    new_managers = self._control_network_managers(remote, row['node_key'], new_control)
                    self._refresh_remote_network_guards(remote, row['node_key'], new_managers)
                except Exception:
                    # 热换 node-control 任一步失败：无论是否在重命名之前失败，均按真实容器状态恢复旧控制容器与原防火墙；
                    # 仅当原控制容器健康与防火墙恢复全部确认后才登记 rolled_back，否则保持 switching_control 供续办。
                    try:
                        failed_new = remote.containers.get(name)
                        if failed_new.id != job['old_container']:
                            failed_new.stop(timeout=5)
                            failed_new.remove()
                    except Exception:
                        pass
                    restored_ok = False
                    try:
                        old_c = remote.containers.get(job['old_container'])
                        old_c.reload()
                        if old_c.name != name:
                            old_c.rename(name)
                        if old_c.status != 'running':
                            old_c.start()
                        node.agent_health(name)
                        restored_managers = self._control_network_managers(remote, row['node_key'], old_c) or old_managers
                        if restored_managers:
                            self._refresh_remote_network_guards(remote, row['node_key'], restored_managers)
                        restored_ok = True
                    except Exception:
                        restored_ok = False
                    if restored_ok:
                        self._clear_remote_node_rollout(node, row, installer.release)
                        if job.get('previous_rolling'):
                            previous = Path(job['journal']).with_name(job['previous_rolling'] + '.json')
                            original_job = json.loads(previous.read_text())
                            if (original_job.pop('superseded_by', None) != job['job_id']
                                    or original_job['job_id'] != job['previous_rolling']
                                    or original_job['journal'] != job['journal']
                                    or not self._prior_control_matches(node, name, row, old_c, original_job)):
                                raise ValueError('接管回退时原节点或维护记录已变化')
                            self._save(original_job)
                            raise NodeSynchronizationWait('已恢复原控制组件，保留原滚动任务等待重试')
                        job['phase'] = 'rolled_back'
                    self._save(job)
                    raise
                # 先持久化新控制验收结果与 phase='rolling'，再清理旧控制容器；
                # 确保删旧后若连接中断，重入仍沿 rolling 续办而绝不误删新控制容器。
                job['target_account_release'] = result['account_release']
                job['control_result'] = result
                job['phase'] = 'rolling'
                self._save(job)
                self.status(node_id, revision, 'rolling', current_release=installer.release)
                try:
                    remote.containers.get(job['old_container']).remove()
                except NotFound:
                    pass

        return self._finish_rolling(node_id, revision, row, node, name, job)

    def _carry_unstarted(self, node, name, job, item, kind, key, carried) -> bool:
        """核对原操作的中央及节点隔离证据，只交接仍在原代次运行的完整角色。"""
        prefix = 'agy_' if kind == 'agy' else ''
        env = item['environment']
        if (env.get('state') != 'ready'
                or any(key in job.get(prefix + field, ()) for field in ('leases', 'fences', 'source_restored'))
                or (not prefix and key in job.get('cc_stop_fences', {}))
                or not all(env.get(column) for column in ROLE_COLUMNS.values())):
            return False
        env_id = env['environment_id']
        if kind == 'agy':
            assignment = self.service.store.agy_assignment(item['account_id'])
            retired = assignment['phase'] == 'retired'
        else:
            connection = self.service.store.database()
            try:
                retired = connection.execute("SELECT 1 FROM account_environments WHERE environment_id=? "
                    "AND state='retired' AND account_id IS NULL", (env_id,)).fetchone() is not None
            finally:
                connection.close()
            assignment = None if retired else self.service.store.assignment(item['account']['id'])
        if retired or (assignment['phase'] == 'ready' and assignment['node_id'] != job['node_id']):
            # 退役或迁出已由归属库核实，不能再向原节点请求隔离。
            job.setdefault('agy_cleared' if kind == 'agy' else 'restored_accounts', []).append(key)
            (job.get('account_failures') or {}).pop(f'{kind}:{key}', None)
            self._save(job)
            return True
        if assignment['phase'] != 'ready' or assignment['revision'] != (item.get('account') or item)['assignment_revision']:
            raise NodeSynchronizationWait('原滚动账号的节点分配正在变更')
        # 远端可能已写入 fencing 而中央还未收到回执，必须沿原操作续办。
        marker = self._fence_marker(node, name, env_id)
        if marker is not None and (marker.get('phase') != 'cancelled' or marker.get('operation_id') == job['job_id']):
            return False
        account = item.get('account', {})
        carried[env_id] = job.get('carried_origins', {}).get(env_id) or {
            'release': job['old_account_release'], 'reference': job['old_account_reference'],
            'generation': env['generation'], 'revision': (account or item)['assignment_revision'],
            'account_id': account.get('id'), 'gateway_account_id': account.get('cc2api_account_id', item.get('account_id')),
            'roles': {role: env[column] for role, column in ROLE_COLUMNS.items()},
        }
        return True

    def _finish_rolling(self, node_id, revision, row, node, name, job, *, carried=None) -> dict:
        """按原作业收尾。跨批时已开始隔离的账号继续恢复，未动账号保留真实来源交给新作业。"""
        release = job['target_release']
        deferred = set()
        if job['phase'] == 'rolling' and job.get('rebuild_needed'):
            self.status(node_id, revision, 'rolling', current_release=release, account_release=job['target_account_release'])
            within_grace = (time.time() - job.get('rolling_started_at', 0)) < _ROLLING_BUSY_GRACE_SECONDS
            # 2a. 逐号滚动 AGY 账号
            for item in job.get('agy_accounts', []):
                account_id = item['account_id']
                account_key = str(account_id)
                environment = item['environment']
                if job.get('carry_only') and environment['environment_id'] not in job['carried_origins']:
                    continue
                if (account_key in job.get('agy_restored', [])
                        or account_key in job.get('agy_cleared', [])):
                    self._compensate_rolling_residual_lease(
                        job, kind='agy', account_key=account_key, account_id=account_id,
                        gateway_id=account_id, name=f'AGY #{account_id}',
                        environment_id=environment['environment_id'],
                    )
                    continue
                if environment['generation'] == 0:
                    job.setdefault('agy_restored', []).append(account_key)
                    self._save(job)
                    continue
                if carried is not None and self._carry_unstarted(node, name, job, item, 'agy', account_key, carried):
                    deferred.add(f'agy:{account_key}')
                    continue
                if within_grace and self._account_busy_for_rolling(account_id):
                    job.setdefault('account_failures', {})[f'agy:{account_key}'] = {
                        'account_id': int(account_id),
                        'kind': 'agy',
                        'name': f'AGY #{account_id}',
                        'environment_id': environment['environment_id'],
                        'stage': 'rolling',
                        'code': 'waiting',
                        'reason': 'AGY 账号正在处理请求，暂跳过待空闲后滚动',
                        'updated_at': time.time(),
                    }
                    self._save(job)
                    continue
                single_stack = ExitStack()
                try:
                    check = single_stack.enter_context(self._agy_lease(item, job))
                    check()
                    # 已有 agy_fences 或 agy_source_restored 时跳过重复 agy-fence（覆盖节点已写 cancelled
                    # 墓碑但中央未落盘 agy_source_restored 的回执丢失窗，交由幂等的 agy-restore-source 续办）。
                    if (account_key not in job.get('agy_fences', {})
                            and account_key not in job.get('agy_source_restored', [])):
                        scope = EnvironmentFence(
                            operation_id=job['job_id'],
                            node_key=row['node_key'],
                            account_id=account_id,
                            environment_id=environment['environment_id'],
                            assignment_revision=item['assignment_revision'],
                            generation=environment['generation'],
                        )
                        receipt = node.agy_environment(name, scope.model_dump(), 'agy-fence')
                        if receipt.get('phase') != 'fenced' or receipt.get('operation_id') != job['job_id']:
                            raise NodeSynchronizationWait('节点 AGY 单号停止回执需要核对')
                        job.setdefault('agy_fences', {})[account_key] = scope.model_dump()
                        self._save(job)
                    # 始终向 _restore_agy_accounts 传入完整 job 并通过 only_account_keys 限定范围，
                    # 防止单号恢复期间 _save_job 将裁剪视图覆写到权威维护日志 current.json。
                    self._restore_agy_accounts(
                        node, name, job, preserve=True,
                        lease_checks={('agy', account_key): check},
                        release_lease=lambda _k, _ak: single_stack.close(),
                        only_account_keys={account_key},
                    )
                    if account_key in job.get('agy_restored', []) or account_key in job.get('agy_cleared', []):
                        (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                    self._save(job)
                except Exception as error:
                    if isinstance(error, (MigrationFailure, NodeSynchronizationWait, RuntimeBusy)) and getattr(error, 'code', None) in (None, 'busy'):
                        job.setdefault('account_failures', {})[f'agy:{account_key}'] = {
                            'account_id': int(account_id),
                            'kind': 'agy',
                            'name': f'AGY #{account_id}',
                            'environment_id': environment['environment_id'],
                            'stage': 'rolling',
                            'code': 'waiting',
                            'reason': 'AGY 账号仍有活动，等待收口后继续滚动',
                            'updated_at': time.time(),
                        }
                        self._save(job)
                    else:
                        self._record_account_failure(
                            job, kind='agy', account_id=account_id, name=f'AGY #{account_id}',
                            environment_id=environment['environment_id'], error=error, stage='rolling',
                        )
                finally:
                    try:
                        single_stack.close()
                    except Exception:
                        pass

            # 2b. 逐号滚动 CC 账号
            for item in job.get('accounts', []):
                account, environment = item['account'], item['environment']
                account_key = str(account['id'])
                account_name = str(account.get('name') or f'claude#{account_key}')
                if job.get('carry_only') and environment['environment_id'] not in job['carried_origins']:
                    continue
                if account_key in job.get('restored_accounts', []):
                    self._compensate_rolling_residual_lease(
                        job, kind='claude', account_key=account_key, account_id=account['id'],
                        gateway_id=account.get('cc2api_account_id'), name=account_name,
                        environment_id=environment['environment_id'],
                    )
                    continue
                if environment['generation'] == 0 or environment['state'] == 'retired' or account.get('deleted_at') is not None:
                    job.setdefault('restored_accounts', []).append(account_key)
                    self._save(job)
                    continue
                if carried is not None and self._carry_unstarted(node, name, job, item, 'claude', account_key, carried):
                    deferred.add(f'claude:{account_key}')
                    continue
                gateway_id = account.get('cc2api_account_id')
                if within_grace and gateway_id is not None and self._account_busy_for_rolling(gateway_id):
                    job.setdefault('account_failures', {})[f'claude:{account_key}'] = {
                        'account_id': int(account['id']),
                        'kind': 'claude',
                        'name': account_name,
                        'environment_id': environment['environment_id'],
                        'stage': 'rolling',
                        'code': 'waiting',
                        'reason': '账号正在处理请求，暂跳过待空闲后滚动',
                        'updated_at': time.time(),
                    }
                    self._save(job)
                    continue
                single_stack = ExitStack()
                try:
                    lease = self._lease(account, job) if carried is None else self._lease(account, job, allow_install_scope=False)
                    check = single_stack.enter_context(lease)
                    check()
                    if account_key not in job.get('cli_identities', {}) and self.version is not None:
                        version = self.version(account)
                        identity = self._cli_identity(node, name, environment, version)
                        job.setdefault('cli_identities', {})[account_key] = {'version': version, 'identity': identity}
                        self._save(job)
                    # 已有 fences 或 source_restored 时跳过重复 fence（覆盖节点已写 cancelled 墓碑
                    # 但中央未落盘 source_restored 的回执丢失窗，交由幂等的 restore-source 续办）。
                    if (account_key not in job.get('fences', {})
                            and account_key not in job.get('source_restored', [])):
                        scope = EnvironmentFence(
                            operation_id=job['job_id'],
                            node_key=row['node_key'],
                            account_id=account['id'],
                            environment_id=environment['environment_id'],
                            assignment_revision=account['assignment_revision'],
                            generation=environment['generation'],
                        )
                        receipt = node.fence_environment(name, scope.model_dump())
                        if receipt.get('phase') != 'fenced' or receipt.get('operation_id') != job['job_id']:
                            raise NodeSynchronizationWait('节点单号停止回执需要核对')
                        job.setdefault('fences', {})[account_key] = scope.model_dump()
                        self._save(job)
                    # 始终向 _restore_accounts 传入完整 job 并通过 only_account_keys 限定单号范围，严禁裁剪覆盖持久日志。
                    self._restore_accounts(
                        node, name, job, preserve=True,
                        lease_checks={('claude', account_key): check},
                        release_lease=lambda _k, _ak: single_stack.close(),
                        only_account_keys={account_key},
                    )
                    if account_key in job.get('restored_accounts', []):
                        (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                    self._save(job)
                except Exception as error:
                    if isinstance(error, (MigrationFailure, NodeSynchronizationWait, RuntimeBusy)) and getattr(error, 'code', None) in (None, 'busy'):
                        job.setdefault('account_failures', {})[f'claude:{account_key}'] = {
                            'account_id': int(account['id']),
                            'kind': 'claude',
                            'name': account_name,
                            'environment_id': environment['environment_id'],
                            'stage': 'rolling',
                            'code': 'waiting',
                            'reason': '账号仍有活动，等待收口后继续滚动',
                            'updated_at': time.time(),
                        }
                        self._save(job)
                    else:
                        self._record_account_failure(
                            job, kind='claude', account_id=account['id'], name=account_name,
                            environment_id=environment['environment_id'], error=error, stage='rolling',
                        )
                finally:
                    try:
                        single_stack.close()
                    except Exception:
                        pass

            failures = [v for k, v in (job.get('account_failures') or {}).items() if k not in deferred]
            if failures:
                if all(item.get('code') == 'waiting' for item in failures):
                    raise NodeSynchronizationWait(str(failures[0].get('reason') or '部分账号仍在处理请求，等待空闲后继续滚动'))
                total_count = len(job.get('accounts', [])) + len(job.get('agy_accounts', []))
                restored_count = (
                    len(set(job.get('restored_accounts', [])))
                    + len(set(job.get('agy_restored', [])) | set(job.get('agy_cleared', [])))
                )
                raise NodeAccountRestorePartialError(failures, restored_count, total_count)

        if carried:
            if job.get('leases') or job.get('agy_leases'):
                raise NodeSynchronizationWait('上批账号租约尚未归还，保留原滚动任务')
            return {}
        self._verify_leases_released_before_complete(job)
        # 仅全部旧 sender 退场后激活内核、清理节点授权并通知对应批次的宿主。
        self._apply_tui_kernel(node, job)
        for finished in dict.fromkeys([*job.get('previous_rollouts', []), release]):
            self._clear_remote_node_rollout(node, row, finished)
            notify_remote_node_completed(self.runtime.deployment, row['node_key'], finished)
        job['account_failures'] = {}
        job['phase'] = 'completed'
        self._save(job)
        control_result = job.get('control_result') or {}
        return {
            **control_result,
            'phase': 'ready',
            'current_release': release,
            'target_release': release,
        }

    def _prepare_tui_kernel(self, node, remote, row: dict, job: dict, target: dict) -> None:
        if 'old_account_reference' not in job:
            frozen = json.loads((node.private / 'maintenance' / (job['job_id'] + '-container.json')).read_text())
            env = dict(value.split('=', 1) for value in frozen['Config'].get('Env', []) if '=' in value)
            job['old_account_reference'] = env.get('V3_ACCOUNT_IMAGE')
        reference = job['old_account_reference']
        identity = image_kernel_identity(target)
        if not reference:
            if identity is not None or job.get('tui_kernel'):
                raise ValueError('原节点控制组件缺少已选账号镜像')
            return
        original = remote.images.get(reference).attrs
        labels = original.get('Config', {}).get('Labels') or {}
        if (labels.get('vibebench.product') != 'v3' or labels.get('vibebench.role') != 'account'
                or labels.get('vibebench.release') != job['old_account_release']):
            raise ValueError('原节点账号镜像与已选组件不符')
        plan = rollout_request(original, target, job['job_id'])
        pending = job.get('pending_kernel')
        if pending:
            # 上一批尚未激活，实际回退来源仍是更早的镜像。仅换控制组件时复用原内核操作。
            if plan is None:
                if (pending['request']['target_image'] != target['Id']
                        or pending['request']['kernel'] != identity):
                    raise ValueError('原滚动内核与目标账号镜像不匹配')
                plan = pending
            else:
                plan['request']['original_image'] = pending['request']['original_image']
        previous = job.get('tui_kernel')
        if previous and (plan is None or any(previous[key] != plan[key] for key in ('image', 'request'))):
            raise ValueError('原节点 V2 内核维护来源已变化')
        if plan is None:
            return
        if identity is not None:
            self._node_tui_kernel(node, {'image': target['Id'], 'request': {'kernel': identity}}, 'verify')
        if previous is None:
            job['tui_kernel'] = {**plan, 'directory': str(Path(json.loads(row['config_json'])['data_root']) / TUI_KERNEL_DIRECTORY)}

    def _node_tui_kernel(self, node, plan: dict, action: str) -> dict:
        root = None if action == 'verify' else Path(plan['directory'])
        command = shlex.join(kernel_command(plan['image'], action, root))
        if root is not None:
            command = shlex.join(['test', '!', '-L', str(root)]) + ' && ' + command
        try:
            output = node._command(command, data=json.dumps(plan['request']).encode(),
                timeout=KERNEL_TIMEOUT, maximum_output=8192)
        except ValueError as error:
            raise ValueError({'verify': 'SSH 节点的配套 V2 内核校验失败',
                'apply': 'SSH 节点的配套 V2 内核激活失败',
                'restore': 'SSH 节点的原 V2 内核恢复失败'}[action]) from error
        return kernel_receipt(action, plan['request'], output)

    def _restore_tui_kernel(self, node, job: dict) -> None:
        kernel = job.get('tui_kernel')
        if kernel and kernel.get('started'):
            kernel['restored'] = self._node_tui_kernel(node, kernel, 'restore')['selection']
            self._save(job)

    def _apply_tui_kernel(self, node, job: dict) -> None:
        kernel = job.get('tui_kernel')
        if kernel:
            kernel['started'] = True
            self._save(job)
            kernel['applied'] = self._node_tui_kernel(node, kernel, 'apply')['selection']
            self._save(job)

    def _cli_identity(self, node, name: str, environment: dict, version: str) -> dict:
        script = profile_reader_source() + ('import json,sys;from pathlib import Path;from account_runtime import read_cli_identity_at;'
            'v=json.load(sys.stdin);print(json.dumps(read_cli_identity_at(Path("/data/environments")/v["environment_id"],'
            'Path("/data/profiles")/v["name"],v["version"])))')
        command = shlex.join(['docker', 'exec', '-i', name, 'python3', '-c', script])
        value = json.loads(node._command(command, data=json.dumps({'environment_id': environment['environment_id'],
            'name': environment['name'], 'version': version}).encode(), timeout=20, maximum_output=8192))
        if not isinstance(value, dict) or set(value) != {'device_id', 'account_uuid', 'source'}:
            raise ValueError('节点CLI身份回执格式无效')
        return value

    def _prior_control_matches(self, node, name: str, row: dict, control, job: dict) -> bool:
        """在中央已升级到新批次时核验上一批次的真实控制组件。

        :param node: 远程 SSH 连接。
        :param name: 节点控制容器名。
        :param row: 当前节点中央记录。
        :param control: 节点当前实际控制容器。
        :param job: 上一批次的维护日志。
        :return: 控制组件与原任务一致时返回 True。
        """
        if (control is None or job.get('node_key') != row['node_key']
                or job.get('config_sha256') != hashlib.sha256(row['config_json'].encode()).hexdigest()):
            return False
        control.reload()
        expected = {'vibebench.product': 'v3', 'vibebench.deployment': self.runtime.deployment,
            'vibebench.cluster-node': row['node_key'], 'vibebench.role': 'node-control',
            'vibebench.release': job['target_release']}
        mounts = [value for value in control.attrs.get('Mounts', []) if value.get('Destination') == '/data']
        config = json.loads(row['config_json'])
        if (any(control.labels.get(key) != value for key, value in expected.items()) or len(mounts) != 1
                or mounts[0].get('Source') != config['data_root'] or mounts[0].get('RW') is not True
                or control.status != 'running'):
            return False
        health = node.agent_health(name)
        if health.get('release') != job['target_release'] or health.get('node_key') != row['node_key']:
            return False
        if job['phase'] == 'rolling':
            result = job.get('control_result') or {}
            env = dict(v.split('=', 1) for v in control.attrs.get('Config', {}).get('Env', []) if '=' in v)
            account_release = env.get('V3_ACCOUNT_RELEASE') or job['target_release']
            return (job.get('rolling_mode') is True and type(job.get('rebuild_needed')) is bool
                and job.get('node_id') == row['id'] and job.get('revision') == row['revision']
                and job.get('journal') == str(node.private / 'maintenance/current.json')
                and job.get('target_account_release') == account_release == result.get('account_release')
                and result.get('release') == job['target_release'] and result.get('container_id') == control.id
                and bool(env.get('V3_ACCOUNT_IMAGE'))
                and result.get('account_reference', env['V3_ACCOUNT_IMAGE']) == env['V3_ACCOUNT_IMAGE']
                and health.get('state') == 'ready' and health.get('protocol') == 1
                and health.get('deployment') == self.runtime.deployment)
        return True

    def _finish_restoring_job(self, remote, node, name: str, control, job: dict) -> None:
        """收口已经验证控制身份的旧版全停恢复任务，沿用其租约及停止回执。"""
        lease_stacks: dict[tuple[str, str], tuple[ExitStack, Callable[[], None]]] = {}

        def acquire_lease(kind: str, account_key: str, context_manager) -> Callable[[], None]:
            stack = ExitStack()
            try:
                check = stack.enter_context(context_manager)
            except BaseException:
                stack.close()
                raise
            lease_stacks[(kind, account_key)] = (stack, check)
            return check

        def release_lease(kind: str, account_key: str) -> None:
            entry = lease_stacks.pop((kind, account_key), None)
            if entry is not None:
                entry[0].close()

        restored_cc = set(job.get('restored_accounts', ()))
        restored_agy = set(job.get('agy_restored', ())) | set(job.get('agy_cleared', ()))
        try:
            for item in job['accounts']:
                account = item['account']
                account_key = str(account['id'])
                if account_key in restored_cc:
                    if account.get('cc2api_account_id') is not None:
                        residual = (job.get('leases') or {}).get(account_key)
                        if residual is not None:
                            self._release_residual_lease(
                                f"/admin/runtime/accounts/{account['cc2api_account_id']}/lease", residual)
                            job['leases'].pop(account_key, None)
                            (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                            self._save(job)
                    continue
                # 旧作业的 tui_install 归属上一版网关记录，收口阶段不再携带旧安装范围以免被新版网关误拒。
                acquire_lease('claude', account_key, self._lease(account, job, allow_install_scope=False))
            for item in job.get('agy_accounts', []):
                account_key = str(item['account_id'])
                if account_key in restored_agy:
                    residual = (job.get('agy_leases') or {}).get(account_key)
                    if residual is not None:
                        self._release_residual_lease(
                            f"/admin/runtime/accounts/{item['account_id']}/lease", residual)
                        job['agy_leases'].pop(account_key, None)
                        (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                        self._save(job)
                    continue
                acquire_lease('agy', account_key, self._agy_lease(item, job))
            for _, check in list(lease_stacks.values()):
                check()
            if job.get('tui_install_gate'):
                self._install_gate(node, control.id, job, 'release')
            self._restore_accounts(
                node,
                name,
                job,
                lease_checks={key: value[1] for key, value in lease_stacks.items()},
                release_lease=release_lease,
            )
            self._verify_leases_released_before_complete(job)
            if job.get('old_container') and job['old_container'] != control.id:
                try:
                    remote.containers.get(job['old_container']).remove()
                except NotFound:
                    pass
            job['account_failures'] = {}
            job['phase'] = 'completed'
            self._save(job)
        finally:
            for key in list(lease_stacks):
                entry = lease_stacks.pop(key, None)
                if entry is not None:
                    try:
                        entry[0].close()
                    except Exception:
                        pass

    def _rebuilt_in_job(self, node, name: str, job: dict, account: dict, environment: dict, scope: dict,
                        selected_image_id: str, selected_release: str) -> bool:
        """核验账号是否已在本次维护作业中按目标镜像推进 1 个代次，供重试跳过原角色复用。

        :param node: 远程 SSH 连接。
        :param name: 节点控制容器名。
        :param job: 当前维护作业日志。
        :param account: 冻结的账号快照。
        :param environment: 冻结的环境快照。
        :param scope: 冻结的隔离范围（含旧代次与 operation_id）。
        :param selected_image_id: 当前控制容器选定的账号镜像实际 ID。
        :param selected_release: 当前控制容器选定的账号镜像发行标识。
        :return: 已确认在同 operation_id 下完成目标镜像重建且三角色运行时返回 True；尚未推进返回 False。
        """
        with self.service.store.lock:
            connection = self.service.store.database()
            try:
                current = connection.execute(
                    'SELECT generation,state,container_id,network_container_id,sender_container_id '
                    'FROM account_environments WHERE environment_id=? AND account_id=?',
                    (environment['environment_id'], account['id'])).fetchone()
            finally:
                connection.close()
        if current is None or current['generation'] == scope['generation']:
            return False
        if (current['generation'] != scope['generation'] + 1
                or str(account['id']) not in job.get('source_restored', [])
                or current['state'] not in ('ready', 'cli_reconcile')
                or not all(current[column] for column in ROLE_COLUMNS.values())):
            raise ValueError('原角色恢复代次已变化')
        self._check_restored_roles(job, environment['environment_id'], current, selected_image_id, selected_release)
        self._check_cancelled_fence(node, name, scope)
        return True

    def _check_restored_roles(self, job: dict, environment_id: str, current: dict, selected_image_id: str,
                              selected_release: str, *, state: str = 'running') -> None:
        """复核本作业已采用的三角色。@param job 原作业。@param environment_id 环境身份。@param current 当前中央记录。
        @param selected_image_id 目标镜像。@param selected_release 账号批次。@param state 运行、停机或隔离中。@return 无。
        """
        remote = self.service.docker(job['node_id'])
        base = {'vibebench.product': 'v3', 'vibebench.deployment': self.runtime.deployment,
            'vibebench.cluster-node': job['node_key'], 'vibebench.environment': environment_id,
            'vibebench.release': selected_release}
        containers = {}
        for role, column in ROLE_COLUMNS.items():
            try:
                container = remote.containers.get(current[column])
            except NotFound:
                raise ValueError('原角色恢复代次已变化') from None
            container.reload()
            expected = {**base, 'vibebench.role': ROLE_LABELS[role]}
            if (container.id != current[column] or any(container.labels.get(key) != value for key, value in expected.items())
                    or container.attrs.get('Image') != selected_image_id):
                raise ValueError('原角色恢复代次已变化')
            if state in ('stopping', 'partial', 'stopped'):
                actual = container.attrs['State']
                # 开始停机时部分角色可能先行退出。只接续同一批角色，最终回执仍须逐一核对 PID。
                if state != 'stopped' and container.status == 'running':
                    if (actual.get('Running') is not True or actual.get('Restarting') or actual.get('Paused')
                            or type(actual.get('Pid')) is not int or actual['Pid'] <= 0):
                        raise ValueError('停用账号的目标角色状态尚未稳定')
                elif (container.status not in ('exited', 'dead', 'created') or actual.get('Running') is not False
                      or actual.get('Restarting') is not False or type(actual.get('Pid')) is not int or actual['Pid'] != 0):
                    raise ValueError('停用账号的目标角色尚未确认停机')
            containers[role] = container
        if state == 'partial' and containers['network'].status == containers['sender'].status == 'running':
            raise ValueError('停用账号的发送器状态已变化')
        if state != 'running':
            return
        cli_ok = current['state'] == 'cli_reconcile' or containers['cli'].status == 'running'
        if containers['network'].status != 'running' or containers['sender'].status != 'running' or not cli_ok:
            raise ValueError('原角色恢复代次已变化')

    @staticmethod
    def _fence_marker(node, name: str, environment_id: str) -> dict | None:
        """读取节点落盘的隔离记录。@param node 节点连接。@param name 控制容器。@param environment_id 环境。@return 隔离记录或尚无记录。"""
        script = ('import json,sys;from pathlib import Path;from account_runtime import _read_json;'
            'p=Path("/data/environments")/json.load(sys.stdin)["environment_id"]/"runtime/node-fence.json"\n'
            'try: marker=_read_json(p)\n'
            'except FileNotFoundError:\n'
            '    if not p.parent.is_dir(): raise\n'
            '    marker=None\n'
            'else:\n'
            '    if not isinstance(marker,dict): raise ValueError("节点隔离记录格式无效")\n'
            'print(json.dumps(marker))')
        return json.loads(node._command(shlex.join(['docker', 'exec', '-i', name, 'python3', '-c', script]),
            data=json.dumps({'environment_id': environment_id}).encode(),
            timeout=15, maximum_output=16384))

    @classmethod
    def _check_cancelled_fence(cls, node, name: str, scope: dict) -> None:
        """复核原作业在节点上的隔离撤销记录。@param node 节点连接。@param name 控制容器。@param scope 原隔离范围。@return 无。"""
        marker = cls._fence_marker(node, name, scope['environment_id'])
        if marker != {'protocol': 1, **scope, 'phase': 'cancelled'}:
            raise ValueError('原角色恢复缺少同一操作停止及撤销证明')

    @staticmethod
    def _cc_scope(job: dict, account: dict, environment: dict) -> dict:
        """按冻结快照还原隔离范围。@param job 原作业。@param account 账号分配。@param environment 原环境。@return 精确隔离范围。"""
        return EnvironmentFence(operation_id=job['job_id'], node_key=job['node_key'], account_id=account['id'],
            environment_id=environment['environment_id'], assignment_revision=account['assignment_revision'],
            generation=environment['generation']).model_dump()

    def _draining_fence(self, node, name: str, job: dict, account: dict, environment: dict) -> dict | None:
        """区分尚未轮到和停止回执丢失。@param node 节点。@param name 控制容器。@param job 原作业。@param account 原账号。@param environment 原环境。@return 已开始的隔离范围或空。"""
        key = str(account['id'])
        # 排空先保存全量列表，逐个写完 CLI 身份才可能发出该账号的第一次停止请求。
        if key not in job.get('cli_identities', {}):
            return None
        scope = self._cc_scope(job, account, environment)
        marker = self._fence_marker(node, name, scope['environment_id'])
        if marker is None:
            return None
        if (marker.get('phase') == 'cancelled' and marker.get('operation_id') != job['job_id']
                and marker.get('protocol') == 1 and marker.get('environment_id') == scope['environment_id']
                and marker.get('node_key') == scope['node_key'] and marker.get('account_id') == scope['account_id']):
            return None
        if (marker.get('protocol') != 1 or marker.get('phase') not in ('fencing', 'fenced', 'cancelled')
                or any(marker.get(key) != value for key, value in scope.items())):
            raise ValueError('排空回退的节点隔离记录与原作业不一致')
        # 远端可能已完成停止，中央尚未来得及登记回执。先补记原范围，再沿原操作撤销。
        job['fences'][key] = scope
        self._save(job)
        return scope

    def _inactive_cc(self, config: dict, account: dict, *, restoring: bool = True) -> bool:
        """核对当前账号意愿与健康资格。@param config 网关回执。@param account 原账号。
        @param restoring 是否允许代替等待节点升级的启用操作先准备环境。@return 是否保持停机。
        """
        gateway_id = account['cc2api_account_id']
        if (not isinstance(config, dict) or type(config.get('account_id')) is not int or config['account_id'] != gateway_id
                or config.get('platform') != 'claude_code' or config.get('auth_type') != 'oauth'
                or config.get('status') not in ('active', 'disabled', 'error')):
            raise ValueError('节点恢复的网关账号身份或状态无效')
        if config['status'] != 'active':
            return True
        # 冻结的 enabled 可能早于管理员的最后操作。接单偏好只管 API，不能代替整体启停。
        connection = self.service.store.database()
        try:
            current = connection.execute('SELECT a.enabled,s.value FROM accounts a '
                "LEFT JOIN app_settings s ON s.key='account_work_control:' || a.id "
                'WHERE a.id=? AND a.cc2api_account_id=? AND a.deleted_at IS NULL',
                (account['id'], gateway_id)).fetchone()
        finally:
            connection.close()
        if current is None:
            raise ValueError('节点恢复的网关账号绑定已变化')
        if not current['enabled']:
            # 重新启用先登记目标、后开放接单。若它恰好在等本节点换版，不能再按旧停用操作停一次。
            if restoring and current['value']:
                operation = json.loads(current['value'])
                if (operation.get('enabled') is True and operation.get('gateway_account_id') == gateway_id
                        and operation.get('phase') in ('pending', 'reconcile') and operation.get('retry') is True):
                    return False
            return True
        control = self.gateway._request('GET', f'/admin/accounts/{gateway_id}/work-control')
        if not isinstance(control, dict) or type(control.get('work_enabled')) is not bool:
            raise ValueError('节点恢复的账号启停状态无效')
        return not control['work_enabled']

    def _restored_cc_row(self, job: dict, account: dict, original: dict) -> dict:
        """读取本作业可能已采用的实际代次，拒绝换绑和跨代。@param job 原作业。@param account 冻结账号。
        @param original 原环境。@return 经中央归属核验的当前环境。
        """
        connection = self.service.store.database()
        try:
            row = connection.execute("""
                SELECT e.* FROM account_environments e JOIN accounts a ON a.id=e.account_id
                JOIN account_node_assignments b ON b.account_id=a.id JOIN cluster_nodes n ON n.id=b.node_id
                WHERE e.environment_id=? AND a.id=? AND a.cc2api_account_id=? AND a.deleted_at IS NULL
                  AND b.node_id=? AND b.revision=? AND b.phase='ready' AND n.node_key=? AND n.deleted_at IS NULL
                """, (original['environment_id'], account['id'], account['cc2api_account_id'], job['node_id'],
                account['assignment_revision'], job['node_key'])).fetchone()
        finally:
            connection.close()
        if (row is None or row['state'] not in ('ready', 'cli_reconcile', 'stopped')
                or row['generation'] not in (original['generation'], original['generation'] + 1)
                or (row['generation'] == original['generation'] and any(row[k] != original[k] for k in ROLE_COLUMNS.values()))):
            raise ValueError('停用账号的节点归属、绑定或环境代次已变化')
        return dict(row)

    def _finish_cc_stop(self, node, name: str, scope: dict, *, start: bool) -> None:
        """沿独立隔离号停机并撤销隔离。@param node 原节点。@param name 控制容器。@param scope 已落盘的停机范围。
        @param start 是否尚未开始隔离。@return 无，未知结果留给原作业重读。
        """
        expected = {'protocol': 1, **scope}
        try:
            if start:
                receipt = node.fence_environment(name, scope)
                if receipt.get('phase') != 'fenced' or any(receipt.get(k) != v for k, v in expected.items()):
                    raise ValueError('停用账号的再次隔离回执不一致')
            # restore-source 会在节点锁内重新核实物理停机，包括上次仅写入 fencing 就断连的情况。
            restored = node.migration_environment(name, scope, 'restore-source')
            if restored != {**expected, 'phase': 'restored'}:
                raise ValueError('停用账号的再次隔离撤销回执不一致')
        except MigrationFailure as error:
            if error.code == 'busy':
                raise NodeSynchronizationWait('停用账号仍有实际工作，等待原工作收口') from None
            raise
        self._check_cancelled_fence(node, name, scope)

    def _settle_cc_restore(self, node, name: str, job: dict, account: dict, environment: dict, *,
                           retry: bool, selected_release: str, image: str | None, inactive: bool,
                           check: Callable[[], None] | None) -> dict | None:
        """核对停用账号或接续本作业内尚未收口的停机，原环境与原隔离记录始终保留。

        :param node: 原节点连接。
        :param name: 节点控制容器。
        :param job: 本次维护作业。
        :param account: 冻结的账号和分配版本。
        :param environment: 升级前的原环境。
        :param retry: 是否已完成原隔离撤销并重入正向恢复。
        :param selected_release: 当前控制容器实际选用的账号批次。
        :param image: 当前选用的账号镜像引用。
        :param inactive: 当前是否仍为停用状态。
        :param check: 本账号的原租约或平台维护门禁复核。
        :return: 已核实撤销的最新隔离范围，撤销未开始的停机并已复用角色时返回 None。
        """
        key = str(account['id'])
        scope = self._cc_scope(job, account, environment)
        if job['fences'].get(key) != scope:
            raise ValueError('停用账号缺少原作业的隔离范围')
        self._check_cc_idle(account)
        assignment = {'node_id': job['node_id'], 'node_key': job['node_key'], 'revision': account['assignment_revision']}
        if retry:
            environment = self._restored_cc_row(job, account, environment)
        marker = self._fence_marker(node, name, environment['environment_id'])
        stop = job.get('cc_stop_fences', {}).get(key) if retry else None
        # 只有节点已经写入本次 fencing/fenced 时才可接续撤销。此时节点已关闭普通绑定读取。
        pending = None
        fenced = False
        if stop is not None:
            current = EnvironmentFence.model_validate(stop['scope']).model_dump()
            previous = EnvironmentFence.model_validate(stop['previous']).model_dump()
            if (stop['job_id'] != job['job_id'] or previous['operation_id'] == current['operation_id']
                    or previous != scope and previous != {**current, 'operation_id': previous['operation_id']}
                    or current != {**scope, 'operation_id': current['operation_id'], 'generation': environment['generation']}
                    or current['operation_id'] == job['job_id'] or stop['gateway_account_id'] != account['cc2api_account_id']
                    or stop['release'] != selected_release or stop['roles'] != {k: environment[k] for k in ROLE_COLUMNS.values()}):
                raise ValueError('停用账号的再次隔离范围已变化')
            if (marker and marker.get('phase') in ('fencing', 'fenced') and marker.get('protocol') == 1
                    and all(marker.get(k) == v for k, v in current.items())):
                pending = current
                fenced = True
            elif marker == {'protocol': 1, **current, 'phase': 'cancelled'}:
                scope = current
            elif marker == {'protocol': 1, **previous, 'phase': 'cancelled'}:
                pending = current
            else:
                raise ValueError('停用账号的再次隔离记录与原作业不一致')
        elif marker != {'protocol': 1, **scope, 'phase': 'cancelled'}:
            raise ValueError('原角色恢复缺少同一操作停止及撤销证明')
        observed = ('fenced', selected_release) if fenced else self.service.remote_cc_state(
            account, environment, self.runtime, assignment, allow_partial=retry)
        if observed is None:
            raise ValueError('停用账号的节点停机回执与原环境不一致')
        state, release = observed
        live = state in ('running', 'partial')
        if retry and (stop is not None or live or environment['generation'] != scope['generation']):
            target = job.get('tui_install_targets', {}).get(key)
            if (not image or selected_release != job.get('target_account_release') or release != selected_release
                    or live and environment['state'] not in ('ready', 'cli_reconcile')
                    or target is not None and target != {'account_id': account['cc2api_account_id'],
                        'environment_id': environment['environment_id'], 'generation': environment['generation'],
                        'release_id': selected_release}):
                raise ValueError('停用账号的目标绑定或镜像来源已变化')
            selected = self.service.docker(job['node_id']).images.get(image)
            if stop is not None and stop['image_id'] != selected.id:
                raise ValueError('停用账号的再次隔离镜像已变化')
            self._check_restored_roles(job, environment['environment_id'], environment, selected.id, selected_release,
                state='stopping' if state == 'running' else state)
            # 角色检查可能跨过一次心跳。真正再次停止前确认本账号仍持有原许可。
            if pending or inactive and live:
                if check:
                    check()
                if not fenced:
                    config = self.gateway._request('GET', f'/admin/runtime/accounts/{account["cc2api_account_id"]}/config')
                    if self._inactive_cc(config, account) != inactive:
                        raise NodeSynchronizationWait('账号启停目标已变化，正在按最新状态恢复')
            if pending and not fenced and not inactive:
                # 节点仍持有上次撤销记录。由原节点在环境锁内撤销迟到停机并接续已有角色。
                node.migration_environment(name, {**pending, 'expected_image_id': selected.id,
                    'previous_fence': stop['previous']}, 'restart-preserved')
                self._check_cancelled_fence(node, name, pending)
                return None
            if inactive and live and pending is None:
                # 原撤销墓碑拒绝同号重放。先保存新隔离意图，保留升级前的 fences 和账号快照供回执追溯。
                pending = {**scope, 'operation_id': uuid.uuid4().hex, 'generation': environment['generation']}
                job.setdefault('cc_stop_fences', {})[key] = {'job_id': job['job_id'], 'previous': scope, 'scope': pending,
                    'gateway_account_id': account['cc2api_account_id'], 'release': selected_release,
                    'image_id': selected.id, 'roles': {k: environment[k] for k in ROLE_COLUMNS.values()}}
                self._save(job)
            if pending:
                self._finish_cc_stop(node, name, pending, start=not fenced)
                scope = pending
                if self.service.remote_stopped_release(account, environment, self.runtime, assignment) != selected_release:
                    raise ValueError('停用账号再次隔离后的停机回执不一致')
                self._check_restored_roles(job, environment['environment_id'], environment, selected.id, selected_release,
                    state='stopped')
                state = 'stopped'
        if inactive:
            if state != 'stopped':
                raise ValueError('停用账号的节点停机回执与原环境不一致')
            self._mirror_stopped_cc(job, account, environment)
        return scope

    def _mirror_stopped_cc(self, job: dict, account: dict, environment: dict) -> None:
        """只同步已确认停止的当前绑定。@param job 原作业。@param account 原账号。@param environment 已核验的实际环境。@return 无。"""
        # 重试可能已写入 stopped。节点检查期间若发生换绑、迁移或重建，旧回执不能覆盖新环境。
        with self.service.store.lock:
            connection = self.service.store.database()
            try:
                with connection:
                    changed = connection.execute("""
                        UPDATE account_environments SET state='stopped'
                        WHERE environment_id=? AND account_id=? AND generation=? AND state IN ('ready','cli_reconcile','stopped')
                          AND container_id IS ? AND sender_container_id IS ? AND network_container_id IS ?
                          AND EXISTS (SELECT 1 FROM accounts a JOIN account_node_assignments b ON b.account_id=a.id
                            JOIN cluster_nodes n ON n.id=b.node_id
                            WHERE a.id=account_environments.account_id AND a.cc2api_account_id=? AND a.deleted_at IS NULL
                              AND b.node_id=? AND b.revision=? AND b.phase='ready' AND n.node_key=? AND n.deleted_at IS NULL)
                        """, (environment['environment_id'], account['id'], environment['generation'],
                        environment['container_id'], environment['sender_container_id'], environment['network_container_id'],
                        account['cc2api_account_id'], job['node_id'], account['assignment_revision'], job['node_key']))
                    if changed.rowcount != 1:
                        raise ValueError('停用账号的节点归属、绑定或环境代次已变化')
            finally:
                connection.close()
            # 首轮恢复可能已登记中继。只撤下本次确认停机的发送器，保留其他账号和后来代次。
            transports = self.service.transports
            key = (job['node_key'], environment['environment_id'], account['assignment_revision'])
            with transports.lock:
                entry = transports.entries.get(key)
                if (entry and not entry.agy and entry.node_id == job['node_id'] and entry.account_id == account['id']
                        and entry.gateway_account_id == account['cc2api_account_id'] and entry.generation == environment['generation']):
                    del transports.entries[key]

    def _record_account_failure(self, job: dict, *, kind: str, account_id: int, name: str,
                                environment_id: str, error: Exception, stage: str = 'restoring') -> None:
        """记录单个账号的脱敏结构化恢复失败原因并持久化，不影响其余账号继续恢复。

        :param job: 当前节点维护作业。
        :param kind: 账号类型（``claude`` 或 ``agy``）。
        :param account_id: 账号数字标识。
        :param name: 展示用账号名称。
        :param environment_id: 环境标识。
        :param error: 本账号触发的异常。
        :param stage: 失败所处阶段。
        :return: None。
        """
        if isinstance(error, CliVersionPrepareError):
            code = 'cli_' + error.code
            cli_version = error.version or None
        elif isinstance(error, NodeSynchronizationWait):
            code = 'waiting'
            cli_version = None
        elif isinstance(error, NodeSshError):
            code = error.reason
            cli_version = None
        elif isinstance(error, RuntimeBusy):
            code = 'busy'
            cli_version = None
        elif isinstance(error, MigrationFailure):
            code = error.code
            cli_version = None
        else:
            code = 'restore_failed'
            cli_version = None
        reason = str(error)[:160] if isinstance(error, NodeSynchronizationWait) else _sanitize_account_reason(error)[:160]
        entry = {
            'account_id': int(account_id),
            'kind': kind,
            'name': str(name)[:80],
            'environment_id': str(environment_id),
            'stage': stage,
            'code': str(code)[:64],
            'reason': reason,
            'updated_at': time.time(),
        }
        if cli_version:
            entry['cli_version'] = cli_version
        job.setdefault('account_failures', {})[f'{kind}:{account_id}'] = entry
        self._save_job(job)

    def _release_account_lease_safely(self, job: dict, *, kind: str, account_id: int, name: str,
                                      environment_id: str,
                                      release_lease: Callable[[str, str], None] | None) -> None:
        """在账号已成功恢复后立即释放其独立网关租约；释放失败时留待下轮补归还，不虚报完成。

        :param job: 当前维护作业。
        :param kind: ``claude`` 或 ``agy``。
        :param account_id: 账号数字标识。
        :param name: 账号名称。
        :param environment_id: 环境标识。
        :param release_lease: 租约释放回调（全停模式或回滚时为 None）。
        :return: None。
        """
        if release_lease is None:
            return
        try:
            release_lease(kind, str(account_id))
        except Exception:
            job.setdefault('account_failures', {})[f'{kind}:{account_id}'] = {
                'account_id': int(account_id),
                'kind': kind,
                'name': str(name)[:80],
                'environment_id': str(environment_id),
                'stage': 'restoring',
                'code': 'lease_release_failed',
                'reason': '账号已恢复但维护租约释放未确认，等待自动补归还',
                'updated_at': time.time(),
            }
            self._save_job(job)

    def _is_fatal_restore_error(self, job: dict, error: Exception) -> bool:
        """判断异常是否属于整节点或网关级不可继续的故障（进程关闭、断连或平台全局门禁失配）。

        :param job: 当前维护作业。
        :param error: 捕获到的异常。
        :return: 必须中止整轮恢复时返回 True；属于单账号隔离故障返回 False。
        """
        if self.stopping.is_set():
            return True
        if isinstance(error, ConnectionError):
            return True
        if isinstance(error, NodeSshError) and error.reason != 'timeout':
            return True
        if isinstance(error, NodeSynchronizationWait) and job.get('platform_operation'):
            return True
        return False

    def _restore_accounts(self, node, name: str, job: dict, *, preserve: bool = True,
                          checks: Sequence[Callable[[], None]] = (),
                          lease_checks: dict[tuple[str, str], Callable[[], None]] | None = None,
                          release_lease: Callable[[str, str], None] | None = None,
                          only_account_keys: set[str] | None = None) -> None:
        """按方向隔离与单账号故障隔离编排恢复全部账号：正向时优先恢复不依赖 npm 的 AGY 账号。

        :param node: 原连接。
        :param name: 节点控制容器。
        :param job: 原维护作业（始终保持完整账号集，供 `_save_job` 安全持久）。
        :param preserve: 正向换版为 True，失败回滚为 False。
        :param checks: 按原账号顺序持有的租约或门禁复核（兼容旧单测调用）。
        :param lease_checks: 按 ``(kind, account_key)`` 索引的逐账号租约核对回调。
        :param release_lease: 独立同步时单账号恢复成功后即刻释放租约的回调。
        :param only_account_keys: 可选单号滚动范围限定集合；传入时仅处理指定 Claude 账号且不在此处抛出整批部分失败异常。
        :return: None；存在任一失败账号时保留已成功结果并抛出 ``NodeAccountRestorePartialError``。
        """
        cc_done_key = 'restored_accounts' if preserve else 'rollback_restored_accounts'
        agy_done_key = 'agy_restored' if preserve else 'rollback_agy_restored'
        agy_cleared_key = 'agy_cleared' if preserve else 'rollback_agy_cleared'
        prior_failures = dict(job.get('account_failures') or {})

        agy_kwargs: dict = {}
        if lease_checks is not None:
            agy_kwargs['lease_checks'] = lease_checks
        if release_lease is not None:
            agy_kwargs['release_lease'] = release_lease
        # 正向恢复时优先恢复不依赖外网 npm 的 AGY 账号，确保单 Claude CLI 异常不拖垮同节点 AGY；
        # 逐号滚动显式传入 only_account_keys 时由外层分别调度 AGY 与 CC，避免越界恢复其他账号。
        if preserve and only_account_keys is None:
            self._restore_agy_accounts(node, name, job, preserve=True, **agy_kwargs)

        # 未失败过的 Claude 账号优先于历史失败账号，缩短健康账号恢复接单时间。
        indexed_accounts = list(enumerate(job['accounts']))
        if preserve and prior_failures:
            indexed_accounts.sort(key=lambda pair: f"claude:{pair[1]['account']['id']}" in prior_failures)

        for index, item in indexed_accounts:
            account, environment = item['account'], item['environment']
            account_key = str(account['id'])
            if only_account_keys is not None and account_key not in only_account_keys:
                continue
            account_name = str(account.get('name') or f'claude#{account_key}')
            if account_key in job.get(cc_done_key, []):
                continue
            check = (lease_checks.get(('claude', account_key)) if lease_checks is not None
                     else (checks[index] if index < len(checks) else None))
            try:
                scope = job['fences'].get(account_key)
                if (scope is None and job.get('phase') == 'rolling_back_control'
                        and job.get('rollback_from', 'draining') == 'draining'):
                    scope = self._draining_fence(node, name, job, account, environment)
                    if scope is None:
                        continue
                resumed = account_key in job.get('source_restored', [])
                if scope and not resumed:
                    node.migration_environment(name, scope, 'restore-source')
                    job.setdefault('source_restored', []).append(account_key)
                    self._save_job(job)
                frozen_identity = job.get('cli_identities', {}).get(account_key)
                if frozen_identity and self._cli_identity(node, name, environment, frozen_identity['version']) != frozen_identity['identity']:
                    raise ValueError('节点恢复后的原CLI设备或账号身份不一致')
                if environment['state'] != 'ready' or account.get('deleted_at') is not None:
                    if account_key not in job.setdefault(cc_done_key, []):
                        job[cc_done_key].append(account_key)
                    (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                    self._save_job(job)
                    self._release_account_lease_safely(job, kind='claude', account_id=account['id'],
                        name=account_name, environment_id=environment['environment_id'], release_lease=release_lease)
                    continue
                control = self.service.docker(job['node_id']).containers.get(name)
                values = dict(value.split('=', 1) for value in control.attrs['Config'].get('Env', []) if '=' in value)
                selected_release = values.get('V3_ACCOUNT_RELEASE') or values.get('V3_RELEASE')
                if not selected_release:
                    raise ValueError('节点恢复缺少实际账号镜像来源')
                projected = {key: value for key, value in account.items() if key not in ('assignment_revision', 'assignment_phase')}
                gateway_id = account.get('cc2api_account_id')
                request = self.service.build_preparation(projected, environment, job['node_key'], account['assignment_revision'],
                    self.runtime, self.gateway, self.quota(account), cli_only=gateway_id is None)
                # 凭据归属 ready 与网关是否允许唤醒相互独立。复用同一份配置，先判断再启动任何角色。
                inactive = gateway_id is not None and self._inactive_cc(request.gateway_config, account)
                retry = preserve and resumed and job.get('phase') in ('restoring', 'rolling')
                if inactive or retry and account_key in job.get('cc_stop_fences', {}):
                    scope = self._settle_cc_restore(node, name, job, account, environment, retry=retry,
                        selected_release=selected_release, image=values.get('V3_ACCOUNT_IMAGE'), inactive=inactive,
                        check=check)
                    if inactive:
                        (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                        self._save_job(job)
                        self._release_account_lease_safely(job, kind='claude', account_id=account['id'],
                            name=account_name, environment_id=environment['environment_id'], release_lease=release_lease)
                        continue
                if job.get('phase') == 'platform_restoring':
                    # 平台回退只为允许恢复的账号复用原角色，保留原代次。角色缺失交由后续准备流程重建。
                    remote = self.service.docker(job['node_id'])
                    try:
                        roles = {role: remote.containers.get(environment[column]) for role, column in ROLE_COLUMNS.items()}
                    except NotFound:
                        pass
                    else:
                        for role in ('network', 'cli', 'sender'):
                            roles[role].start()
                elif preserve and scope and self.service.preparation_capabilities(job['node_id'], name)['restart']:
                    selected = self.service.docker(job['node_id']).images.get(values['V3_ACCOUNT_IMAGE'])
                    if not self._rebuilt_in_job(node, name, job, account, environment, scope, selected.id, selected_release):
                        node.migration_environment(name, {**scope, 'expected_image_id': selected.id}, 'restart-preserved')
                peer = self.service.deliver_preparation(job['node_id'], name, request, operation_id=job['job_id'])
                if frozen_identity and self._cli_identity(node, name, environment, frozen_identity['version']) != frozen_identity['identity']:
                    raise ValueError('节点准备后原CLI设备或账号身份不一致')
                assignment = self.service.store.assignment(account['id'])
                if assignment['node_id'] != job['node_id'] or assignment['revision'] != account['assignment_revision']:
                    raise ValueError('节点恢复期间原账号归属已变化')
                binding = self.service._adopt_remote(account, environment, assignment, self.service.store.get(job['node_id']), peer,
                    self.runtime, self.gateway, cli_only=account.get('cc2api_account_id') is None, maintenance=True,
                    expected_release=selected_release)
                if preserve and self._install_account_scope(job, account, environment):
                    # 只登记已核验并发布的目标绑定，下一次安装据此核对相邻代次。
                    job.setdefault('tui_install_targets', {})[account_key] = {key: binding[key] for key in
                        ('account_id', 'environment_id', 'generation', 'release_id')}
                if account_key not in job.setdefault(cc_done_key, []):
                    job[cc_done_key].append(account_key)
                (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                self._save_job(job)
                self._release_account_lease_safely(job, kind='claude', account_id=account['id'],
                    name=account_name, environment_id=environment['environment_id'], release_lease=release_lease)
            except Exception as error:
                if self._is_fatal_restore_error(job, error):
                    raise
                self._record_account_failure(job, kind='claude', account_id=account['id'], name=account_name,
                    environment_id=environment['environment_id'], error=error, stage='restoring' if preserve else 'rolling_back')

        if not preserve:
            self._restore_agy_accounts(node, name, job, preserve=False, **agy_kwargs)

        failures = list((job.get('account_failures') or {}).values())
        if failures and only_account_keys is None:
            if all(item.get('code') == 'waiting' for item in failures):
                raise NodeSynchronizationWait(str(failures[0].get('reason') or '节点账号仍在等待原操作收口'))
            total_count = len(job.get('accounts', [])) + len(job.get('agy_accounts', []))
            restored_count = (
                len(set(job.get(cc_done_key, [])))
                + len(set(job.get(agy_done_key, [])) | set(job.get(agy_cleared_key, [])))
            )
            raise NodeAccountRestorePartialError(failures, restored_count, total_count)

    def _mirror_agy_remote(self, account_id: int, environment: dict, assignment_revision: int,
                           node_id: int, actual: dict) -> None:
        """核对 AGY 身份与归属后，将节点实际环境状态原子镜像回中央库。

        :param account_id: 网关 AGY 账号 ID。
        :param environment: 维护前冻结的中央环境快照。
        :param assignment_revision: 冻结的节点分配版本。
        :param node_id: 当前所属 SSH 节点 ID。
        :param actual: 节点返回的最新环境投影。
        :return: None。
        """
        if (not isinstance(actual, dict) or actual.get('gateway_account_id') != account_id
                or actual.get('platform') != 'antigravity' or actual.get('account_id') is not None
                or actual.get('environment_id') != environment['environment_id']
                or actual.get('name') != f'agy:{account_id}'
                or type(actual.get('generation')) is not int or actual['generation'] < environment['generation']
                or actual.get('state') not in ('ready', 'stopped')
                or actual.get('isolation_version') != ISOLATION_VERSION):
            raise ValueError('节点 AGY 环境回执与中央身份不一致')
        before = json.loads(environment['fingerprint_json'])
        after = json.loads(actual['fingerprint_json'])
        if any(before.get(key) != after.get(key) for key in ('hostname', 'machine_id', 'mac', 'tz', 'lang')):
            raise ValueError('节点 AGY 环境的持久身份发生不匹配')
        if 'agy_account_deletion' in before:
            # 节点镜像只返回运行指纹，中央删除意图直到账号提交和归档都必须可恢复。
            after['agy_account_deletion'] = before['agy_account_deletion']
            actual = {**actual, 'fingerprint_json': json.dumps(after)}
        fields = ('fingerprint_json', 'generation', 'container_id', 'state', 'network_container_id',
            'sender_container_id', 'isolation_version')
        with self.service.store.lock:
            connection = self.service.store.database()
            try:
                with connection:
                    current = connection.execute('SELECT b.node_id,b.revision,b.phase FROM agy_node_assignments b '
                        'JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=? AND n.deleted_at IS NULL',
                        (account_id,)).fetchone()
                    if current is None or tuple(current) != (node_id, assignment_revision, 'ready'):
                        raise ValueError('节点恢复期间 AGY 账号归属已变化')
                    result = connection.execute('UPDATE account_environments SET '
                        + ','.join(key + '=?' for key in fields)
                        + ' WHERE environment_id=? AND account_id IS NULL AND generation<=?',
                        (*(actual[key] for key in fields), environment['environment_id'], actual['generation']))
                    if result.rowcount != 1:
                        raise ValueError('中央 AGY 环境代次已变化，请重新读取')
            finally:
                connection.close()

    def _adopt_agy_remote(self, account_id: int, environment: dict, assignment_revision: int,
                          node_id: int, peer: dict, selected_release: str) -> dict | None:
        """核对 AGY 准备回执、更新中央镜像并重新登记节点中继通道。

        :param account_id: 网关 AGY 账号 ID。
        :param environment: 冻结的中央环境。
        :param assignment_revision: 冻结分配版本。
        :param node_id: 节点 ID。
        :param peer: 节点 agy-prepare 回执。
        :param selected_release: 节点当前控制容器选定的账号批次。
        :return: 已登记发送绑定，或容量等待时返回 None。
        """
        node_row = self.service.store.get(node_id)
        if (peer.get('protocol') != 1 or peer.get('node_key') != node_row['node_key']
                or peer.get('assignment_revision') != assignment_revision):
            raise ValueError('节点 AGY 恢复回执归属不一致')
        actual, binding = peer.get('environment'), peer.get('binding')
        if binding is None:
            if peer.get('preparation_reason') == 'waiting_capacity':
                self._mirror_agy_remote(account_id, environment, assignment_revision, node_id, actual)
                return None
            raise ValueError('节点 AGY 发送器恢复尚未就绪')
        if (not isinstance(binding, dict) or binding.get('account_id') != account_id
                or binding.get('environment_id') != environment['environment_id']
                or not isinstance(actual, dict) or binding.get('generation') != actual.get('generation')
                or binding.get('release_id') != selected_release
                or not isinstance(binding.get('secret'), str) or not 32 <= len(binding['secret']) <= 256
                or not all(isinstance(actual.get(field), str) for field in ROLE_COLUMNS.values())):
            raise ValueError('节点 AGY 发送绑定或角色回执无效')
        address = str(ipaddress.ip_address(peer.get('sender_address', '')))
        self._mirror_agy_remote(account_id, environment, assignment_revision, node_id, actual)
        node = self.service.connection(node_id)
        path = node.sender_socket(environment['environment_id'], address)
        self.service.transports.register(NodeTransport(node_id, node_row['node_key'], account_id,
            environment['environment_id'], assignment_revision, actual['generation'], path, binding['secret'],
            agy=True, gateway_account_id=account_id, release_id=binding['release_id'],
            binding_capabilities=extract_binding_capabilities(binding)))
        return binding

    def _restore_agy_accounts(self, node, name: str, job: dict, *, preserve: bool = True,
                              lease_checks: dict[tuple[str, str], Callable[[], None]] | None = None,
                              release_lease: Callable[[str, str], None] | None = None,
                              only_account_keys: set[str] | None = None) -> None:
        """在节点组件切换或回滚后撤销 AGY 隔离并按单账号故障隔离原地恢复运行角色。

        :param node: 远程 SSH 连接。
        :param name: 节点控制容器名称。
        :param job: 节点维护持久日志。
        :param preserve: 正向换批为 True，失败回滚恢复旧版为 False。
        :param lease_checks: 按 ``(kind, account_key)`` 索引的租约核对回调。
        :param release_lease: 独立同步时单账号恢复成功后即刻释放租约的回调。
        :return: None；单账号失败记录至 ``job['account_failures']``，不阻塞其余账号。
        """
        agy_accounts = job.get('agy_accounts') or []
        if not agy_accounts:
            return
        agy_done_key = 'agy_restored' if preserve else 'rollback_agy_restored'
        agy_cleared_key = 'agy_cleared' if preserve else 'rollback_agy_cleared'
        control = self.service.docker(job['node_id']).containers.get(name)
        values = dict(value.split('=', 1) for value in control.attrs['Config'].get('Env', []) if '=' in value)
        selected_release = values.get('V3_ACCOUNT_RELEASE') or values.get('V3_RELEASE')
        if not selected_release:
            raise ValueError('节点恢复缺少实际 AGY 账号镜像来源')
        selected_reference = values.get('V3_ACCOUNT_IMAGE')
        for item in agy_accounts:
            account_id = item['account_id']
            account_key = str(account_id)
            if only_account_keys is not None and account_key not in only_account_keys:
                continue
            account_name = f'AGY #{account_id}'
            environment = item['environment']
            source = job.get('carried_origins', {}).get(environment['environment_id'], {})
            old_reference = source.get('reference', job.get('old_account_reference'))
            image_changed = preserve and (
                selected_release != source.get('release', job.get('old_account_release'))
                or (bool(old_reference) and bool(selected_reference) and selected_reference != old_reference)
            )
            revision = item['assignment_revision']
            if account_key in job.get(agy_cleared_key, []) or account_key in job.get(agy_done_key, []):
                continue
            try:
                if lease_checks is not None and ('agy', account_key) in lease_checks:
                    lease_checks[('agy', account_key)]()
                scope = job.get('agy_fences', {}).get(account_key)
                if scope and account_key not in job.get('agy_source_restored', []):
                    node.agy_environment(name, scope, 'agy-restore-source')
                    job.setdefault('agy_source_restored', []).append(account_key)
                    self._save_job(job)
                wake_ready = environment['state'] == 'ready'
                configuration = None
                if wake_ready:
                    try:
                        configuration = self.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config')
                    except Exception as error:
                        cause = error.__cause__ if not isinstance(error, HTTPError) else error
                        if isinstance(cause, HTTPError) and cause.code == 404:
                            wake_ready = False
                        else:
                            raise
                    else:
                        if (configuration.get('account_id') != account_id or configuration.get('platform') != 'antigravity'
                                or configuration.get('auth_type') != 'oauth'):
                            raise ValueError('AGY 网关账号身份已变化')
                        if (configuration.get('status') != 'active' or configuration.get('work_enabled') is False
                                or configuration.get('credential_state', {}).get('phase') != 'ready'):
                            wake_ready = False
                if not wake_ready:
                    with self.service.store.lock:
                        connection = self.service.store.database()
                        try:
                            current_row = connection.execute(
                                'SELECT generation,state,container_id,network_container_id,sender_container_id '
                                'FROM account_environments WHERE environment_id=? AND account_id IS NULL',
                                (environment['environment_id'],)).fetchone()
                        finally:
                            connection.close()
                    current_env = dict(current_row) if current_row is not None else None
                    if preserve and current_env is not None and current_env['generation'] > environment['generation']:
                        # 上一轮已按新批次完成恢复并镜像中央库，但在写维护日志前中断；补记已恢复，避免旧代次冲突。
                        if account_key not in job.setdefault(agy_done_key, []):
                            job[agy_done_key].append(account_key)
                        (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                        self._save_job(job)
                        self._release_account_lease_safely(job, kind='agy', account_id=account_id,
                            name=account_name, environment_id=environment['environment_id'], release_lease=release_lease)
                        continue
                    source_env = current_env if current_env is not None else environment
                    has_roles = any(source_env.get(column) for column in ROLE_COLUMNS.values())
                    needs_stop = source_env['state'] == 'ready'
                    if image_changed and has_roles:
                        # 停机 AGY 环境的旧批次容器在换批时原地摘除，保留个人资料与内核供后续按新镜像冷启。
                        clear_request = AgyControl(node_key=job['node_key'], account_id=account_id,
                            environment_id=environment['environment_id'], assignment_revision=revision,
                            generation=environment['generation'], action='rebuild', body={}).model_dump()
                        reply = node.agy_environment(name, clear_request, 'agy-control')
                        self._mirror_agy_remote(account_id, environment, revision, job['node_id'], reply['environment'])
                    elif image_changed and any(environment.get(column) for column in ROLE_COLUMNS.values()):
                        # 上一轮已完成摘除并镜像中央库，但在写维护日志前中断；补记已清理且避免重复摘除。
                        if needs_stop:
                            self._mirror_agy_remote(account_id, environment, revision, job['node_id'],
                                {**environment, 'state': 'stopped', 'container_id': None,
                                 'network_container_id': None, 'sender_container_id': None})
                    elif needs_stop:
                        self._mirror_agy_remote(account_id, environment, revision, job['node_id'],
                            {**environment, 'state': 'stopped'})
                    if account_key not in job.setdefault(agy_cleared_key, []):
                        job[agy_cleared_key].append(account_key)
                    (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                    self._save_job(job)
                    self._release_account_lease_safely(job, kind='agy', account_id=account_id,
                        name=account_name, environment_id=environment['environment_id'], release_lease=release_lease)
                    continue
                request = AgyPreparation(node_key=job['node_key'], account_id=account_id,
                    environment_id=environment['environment_id'], assignment_revision=revision,
                    generation=environment['generation'], environment=environment,
                    configuration=configuration, wake=True).model_dump(exclude_none=True)
                peer = node.agy_environment(name, request, 'agy-prepare')
                binding = self._adopt_agy_remote(account_id, environment, revision, job['node_id'], peer, selected_release)
                if binding is None:
                    # 容量等待未取得有效发送绑定，严禁记入 agy_restored，保留在待重试集合以便容量释放后单独重试。
                    job.setdefault('account_failures', {})[f'agy:{account_key}'] = {
                        'account_id': int(account_id),
                        'kind': 'agy',
                        'name': account_name,
                        'environment_id': environment['environment_id'],
                        'stage': 'restoring' if preserve else 'rolling_back',
                        'code': 'waiting_capacity',
                        'reason': '节点可用容量不足，等待释放后自动重试',
                        'updated_at': time.time(),
                    }
                    self._save_job(job)
                    continue
                if account_key not in job.setdefault(agy_done_key, []):
                    job[agy_done_key].append(account_key)
                (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                self._save_job(job)
                self._release_account_lease_safely(job, kind='agy', account_id=account_id,
                    name=account_name, environment_id=environment['environment_id'], release_lease=release_lease)
            except Exception as error:
                if self._is_fatal_restore_error(job, error):
                    raise
                self._record_account_failure(job, kind='agy', account_id=account_id, name=account_name,
                    environment_id=environment['environment_id'], error=error, stage='restoring' if preserve else 'rolling_back')

    def _rollback_control(self, remote, node, name: str, job: dict, *,
                          release_lease: Callable[[str, str], None] | None = None) -> None:
        """在控制容器切换失败后恢复原控制容器与账号，并确认所有排他租约已归还后才写入 rolled_back。

        :param remote: 远程节点 Docker 客户端。
        :param node: 远程 SSH 节点连接。
        :param name: 节点控制容器名。
        :param job: 当前维护作业日志。
        :param release_lease: 本次 ``install()`` 活跃租约释放回调（独立重入或全停回滚时为 None）。
        :return: None；存在租约归还未确认时保持 ``rolling_back_control`` 供下次重试补归还。
        """
        try:
            helper = remote.containers.get('flower-node-backup-' + job['job_id'][:24])
        except NotFound:
            helper = None
        if helper is not None:
            helper.reload()
            if helper.labels.get('flower.maintenance.job') != job['job_id'] or helper.attrs['Image'] != job['old_image']:
                raise ValueError('原节点备份进程身份需要核对')
            if helper.attrs.get('State', {}).get('Running') is True:
                raise NodeSynchronizationWait('原节点备份仍在收口，完成后恢复原组件')
        if job['phase'] != 'rolling_back_control':
            job['rollback_from'] = job['phase']
            # 进入回滚方向时清空独立回滚成功集与正向残留失败记录，绝不沿用正向成功集跳过停机账号。
            job['rollback_restored_accounts'] = []
            job['rollback_agy_restored'] = []
            job['rollback_agy_cleared'] = []
            job['account_failures'] = {}
        job['phase'] = 'rolling_back_control'
        self._save(job)
        original = remote.containers.get(job['old_container'])
        try:
            candidate = remote.containers.get(name)
        except NotFound:
            candidate = None
        if candidate is not None and candidate.id != original.id:
            if (candidate.labels.get('vibebench.cluster-node') != job['node_key']
                    or candidate.labels.get('vibebench.release') != job['target_release']):
                raise ValueError('节点回退发现不同归属的候选组件')
            candidate.stop(timeout=5)
            candidate.reload()
            if candidate.attrs.get('State', {}).get('Running') is not False:
                raise ValueError('候选控制组件尚未确认停止')
            candidate.remove()
        self._restore_tui_kernel(node, job)
        original.reload()
        if original.name != name:
            original.rename(name)
        if job['old_running'] or job['accounts'] or job.get('agy_accounts'):
            original.start()
            deadline = time.monotonic() + 20
            while True:
                try:
                    health = node.agent_health(name)
                    if health.get('release') != job['old_release'] or health.get('node_key') != job['node_key']:
                        raise ValueError('原节点控制组件身份不一致')
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.2)
            if job.get('tui_install_gate'):
                self._install_gate(node, original.id, job, 'release')
            # 重入 rolling_back_control 时先清理已回滚账号上次残留的租约证明，避免旧 lease_release_failed 阻断收口。
            if not job.get('platform_operation') and release_lease is None:
                done_cc = set(job.get('rollback_restored_accounts', ()))
                done_agy = set(job.get('rollback_agy_restored', ())) | set(job.get('rollback_agy_cleared', ()))
                for item in job.get('accounts', []):
                    account = item['account']
                    account_key = str(account['id'])
                    if account_key in done_cc and account.get('cc2api_account_id') is not None:
                        residual = (job.get('leases') or {}).get(account_key)
                        if residual is not None:
                            self._release_residual_lease(
                                f"/admin/runtime/accounts/{account['cc2api_account_id']}/lease", residual)
                            job['leases'].pop(account_key, None)
                            (job.get('account_failures') or {}).pop(f'claude:{account_key}', None)
                            self._save(job)
                for item in job.get('agy_accounts', []):
                    account_key = str(item['account_id'])
                    if account_key in done_agy:
                        residual = (job.get('agy_leases') or {}).get(account_key)
                        if residual is not None:
                            self._release_residual_lease(
                                f"/admin/runtime/accounts/{item['account_id']}/lease", residual)
                            job['agy_leases'].pop(account_key, None)
                            (job.get('account_failures') or {}).pop(f'agy:{account_key}', None)
                            self._save(job)
            self._restore_accounts(node, name, job, preserve=False, release_lease=release_lease)
        # 写入 rolled_back 终态前必须主动收口仍持有的活跃租约并核验无残留证明，杜绝回滚后遗留永久 503 租约。
        if not job.get('platform_operation'):
            if release_lease is not None:
                for item in job.get('accounts', []):
                    try:
                        release_lease('claude', str(item['account']['id']))
                    except Exception:
                        pass
                for item in job.get('agy_accounts', []):
                    try:
                        release_lease('agy', str(item['account_id']))
                    except Exception:
                        pass
            self._verify_leases_released_before_complete(job)
        job['account_failures'] = {}
        job['phase'] = 'rolled_back'
        self._save(job)

    def recover_original(self, node_id: int) -> None:
        """在账号恢复前的失败中恢复原控制和角色。

        :param node_id: 原节点。
        :return: None；已开始恢复新账号的操作保留新现场继续核对。
        """
        row = self.service.store.get(node_id)
        node = self.service.connection(node_id)
        path = node.private / 'maintenance/current.json'
        if not path.exists():
            return
        job = json.loads(path.read_text())
        if job['phase'] not in ('draining', 'fenced', 'backed_up', 'switching', 'rolling_back_control'):
            return
        if (job['node_key'] != row['node_key']
                or job['config_sha256'] != hashlib.sha256(row['config_json'].encode()).hexdigest()):
            raise ValueError('原节点回退连接归属已变化')
        self._rollback_control(self.service.docker(node_id), node,
            node_container_name(self.runtime.deployment, row['node_key']), job)

    def environment_snapshot(self, row: dict, account: dict, *, quiescent: bool = True) -> dict:
        """核对远程实际角色和执行占用，供原宿主排空与健康验收。

        :param row: 中央当前环境。
        :param account: 中央原账号。
        :param quiescent: 冻结维护快照时另核对工作与租约排空。
        :return: 原快照格式的远程事实，秘密保持在节点内部。
        """
        if account.get('deleted_at') is not None and row['state'] == 'retired' and not any(row.get(column) for column in ROLE_COLUMNS.values()):
            return {**{key: row.get(key) for key in ('environment_id', 'generation', 'state', 'name', 'account_id')},
                'node_kind': 'ssh', 'roles': {}, 'origin': None, 'blockers': []}
        assignment = self.service.store.assignment(account['id'])
        node_row = self.service.store.get(assignment['node_id'])
        connection = self.service.store.database()
        try:
            pending = connection.execute("SELECT * FROM node_migrations WHERE account_id=? AND phase='reconcile'",
                (account['id'],)).fetchone()
        finally:
            connection.close()
        paused = pending is not None and self._paused_environment(dict(pending), node_row['id'])
        saved = json.loads(node_row['preparation_json']) if node_row['preparation_json'] else {}
        staged = False
        if saved.get('state') != 'prepared':
            path = self.service.connection(node_row['id']).private / 'maintenance/current.json'
            job = json.loads(path.read_text()) if path.exists() else {}
            gate = UPDATE_GATE.state()
            staged = (quiescent and job.get('phase') == 'backed_up' and gate.get('phase') == 'blocked'
                and job.get('platform_operation') == gate.get('operation_id') and job.get('platform_epoch') == gate.get('epoch')
                and job.get('node_key') == node_row['node_key']
                and job.get('config_sha256') == hashlib.sha256(node_row['config_json'].encode()).hexdigest())
            if not staged:
                raise NodeSynchronizationWait('节点组件正在同步或等待原任务核对')
            control = self.service.docker(node_row['id']).containers.get(job['old_container'])
            control.reload()
            if control.attrs.get('State', {}).get('Running') is not False or control.attrs.get('State', {}).get('Pid') != 0:
                raise NodeSynchronizationWait('已备份原节点的控制组件重新出现活动')
            self._check_platform(job)
            self._rows(node_row['id'])
        peer = None
        if quiescent and not staged and not paused:
            self._rows(node_row['id'])
            if self.version is None:
                raise ValueError('节点快照缺少原CLI版本选择器')
            node = self.service.connection(node_row['id'])
            request = NodeInspection(node_key=node_row['node_key'], account_id=account['id'], environment_id=row['environment_id'],
                assignment_revision=assignment['revision'], version=self.version(account))
            peer = node.prepare_environment(node_container_name(self.runtime.deployment, node_row['node_key']), request.model_dump(), inspect=True)
            if (peer.get('environment_id') != row['environment_id'] or peer.get('account_id') != account['id']
                    or peer.get('generation') != row['generation'] or peer.get('busy') is not False):
                raise NodeSynchronizationWait('节点实际代次或持久执行登记仍需收口')
            if account.get('cc2api_account_id') is not None:
                lease = self.gateway._request('GET', f'/admin/runtime/accounts/{account["cc2api_account_id"]}/lease')
                if (lease.get('active') or lease.get('waiting') or lease.get('lease') or lease.get('holders')
                        or lease.get('importing') or lease.get('tui_pending') is True):
                    raise NodeSynchronizationWait('节点账号API或租约仍在使用')
        gateway_id = account.get('cc2api_account_id')
        inactive_stopped = False
        if (not paused and row['state'] == 'stopped' and gateway_id is not None and account.get('deleted_at') is None
                and any(row.get(column) for column in ROLE_COLUMNS.values())):
            config = self.gateway._request('GET', f'/admin/runtime/accounts/{gateway_id}/config')
            inactive_stopped = self._inactive_cc(config, account, restoring=False)
            if inactive_stopped and peer is not None and (peer.get('protocol') != 1
                    or peer.get('node_key') != node_row['node_key'] or peer.get('state') != 'stopped'
                    or peer.get('gateway_account_id') != gateway_id or peer.get('assignment_revision') != assignment['revision']):
                raise ValueError('停机账号的节点状态或归属已变化')
        remote = self.service.docker(node_row['id'])
        roles, releases, images, references = {}, set(), set(), set()
        for role, column in ROLE_COLUMNS.items():
            if not row.get(column):
                continue
            container = remote.containers.get(row[column])
            container.reload()
            expected = {'vibebench.product': 'v3', 'vibebench.deployment': self.runtime.deployment,
                'vibebench.environment': row['environment_id'], 'vibebench.cluster-node': node_row['node_key'],
                'vibebench.role': ROLE_LABELS[role]}
            if any(container.labels.get(key) != value for key, value in expected.items()):
                raise ValueError('远程角色实际归属与中央环境不一致')
            if inactive_stopped:
                state = container.attrs['State']
                if (container.id != row[column] or container.status not in ('exited', 'dead', 'created')
                        or state.get('Running') is not False or state.get('Restarting') is not False
                        or type(state.get('Pid')) is not int or state['Pid'] != 0):
                    raise ValueError('停用账号的原角色尚未确认停止')
                references.add(container.attrs['Config']['Image'])
            if (staged or paused) and (container.attrs.get('State', {}).get('Running') is not False or container.attrs.get('State', {}).get('Pid') != 0):
                raise NodeSynchronizationWait('已备份节点的账号角色重新出现活动')
            if peer is not None and peer.get('role_status', {}).get(role) != container.status:
                raise ValueError('节点运行时角色来源与实际容器不一致')
            roles[role] = {'id': container.id, 'state': container.status, 'image_id': container.attrs['Image']}
            releases.add(container.labels.get('vibebench.release'))
            images.add(container.attrs['Image'])
            if quiescent and role == 'cli' and container.status == 'running':
                observed = container.exec_run(['python3', '-I', '/usr/local/bin/v3-cli-control', 'orphans'])
                if observed.exit_code or not isinstance(observed.output, bytes) or len(observed.output) > 65536:
                    raise NodeSynchronizationWait('节点CLI实际进程证据尚未确认')
                if json.loads(observed.output).get('orphans') != []:
                    raise NodeSynchronizationWait('节点CLI仍有原实际工作，继续等待')
        if roles and (len(roles) != 3 or len(releases) != 1 or len(images) != 1):
            raise ValueError('远程三角色来源尚未完整核对')
        release = next(iter(releases)) if releases else None
        origin = None
        if images:
            reference = os.environ['V3_ACCOUNT_IMAGE']
            actual = next(iter(images))
            if paused:
                # 源角色已按原冻结ID核验并停止，升级保留其原镜像，原迁移恢复时再创建目标角色。
                reference = container.attrs['Config']['Image']
                verified = True
            elif inactive_stopped and references != {reference}:
                # 保留原角色的真实旧批次，不能把已停止的旧镜像当成当前镜像。
                directory = self.service.connection(node_row['id']).private / 'maintenance'
                reference = stopped_account_reference(directory, node_row, self.runtime.deployment, assignment,
                    row, gateway_id, release, actual)
                verified = references == {reference}
            elif saved.get('account_reference') == reference and saved.get('account_image_id') == actual:
                verified = True
            else:
                original = self.service.local_client.images.get(reference)
                key = (node_row['node_key'], reference, actual, original.attrs['Id'])
                if key not in self.image_proofs:
                    self.image_proofs[key] = (actual == original.attrs['Id'] or
                        image_config_digest(remote, actual) == image_config_digest(self.service.local_client, reference))
                verified = self.image_proofs[key]
            if not verified:
                raise ValueError('远程账号镜像内容与受信来源不一致')
            if inactive_stopped and peer is not None and peer.get('runtime_release') != release:
                raise ValueError('停机账号的节点镜像来源与实际容器不一致')
            origin = {'release': release, 'image_id': actual, 'reference': reference, 'verified': True}
        return {**{key: row.get(key) for key in ('environment_id', 'generation', 'state', 'name', 'account_id')},
            'gateway_account_id': gateway_id, 'assignment_revision': assignment['revision'], 'inactive_stopped': inactive_stopped,
            'node_kind': 'ssh', 'node_id': node_row['id'], 'roles': roles, 'origin': origin, 'blockers': []}

    def agy_environment_snapshot(self, row: dict, assignment: dict, *, quiescent: bool = True) -> dict:
        """核对远程 SSH 节点上 AGY 环境的实际角色、镜像来源和排空状态。

        :param row: 中央当前环境行。
        :param assignment: 中央 AGY 节点分配记录。
        :param quiescent: 冻结平台维护快照时同步核对在途活动与租约排空。
        :return: 与中央快照格式一致的脱敏远程事实。
        """
        account_id = assignment['account_id']
        base = {**{key: row.get(key) for key in ('environment_id', 'generation', 'state', 'name', 'account_id')},
            'platform': 'antigravity', 'gateway_account_id': account_id}
        if (assignment['phase'] == 'retired' and row['state'] == 'stopped'
                and not any(row.get(column) for column in ROLE_COLUMNS.values())):
            return {**base, 'node_kind': 'ssh', 'roles': {}, 'origin': None, 'blockers': []}
        node_row = self.service.store.get(assignment['node_id'])
        saved = json.loads(node_row['preparation_json']) if node_row['preparation_json'] else {}
        staged = False
        if saved.get('state') != 'prepared':
            path = self.service.connection(node_row['id']).private / 'maintenance/current.json'
            job = json.loads(path.read_text()) if path.exists() else {}
            gate = UPDATE_GATE.state()
            staged = (quiescent and job.get('phase') == 'backed_up' and gate.get('phase') == 'blocked'
                and job.get('platform_operation') == gate.get('operation_id') and job.get('platform_epoch') == gate.get('epoch')
                and job.get('node_key') == node_row['node_key']
                and job.get('config_sha256') == hashlib.sha256(node_row['config_json'].encode()).hexdigest())
            if not staged:
                raise NodeSynchronizationWait('节点组件正在同步或等待原任务核对')
            control = self.service.docker(node_row['id']).containers.get(job['old_container'])
            control.reload()
            if control.attrs.get('State', {}).get('Running') is not False or control.attrs.get('State', {}).get('Pid') != 0:
                raise NodeSynchronizationWait('已备份原节点的控制组件重新出现活动')
            self._check_platform(job)
            self._rows(node_row['id'])
            self._agy_rows(node_row['id'])
        peer_roles = None
        peer_kernel = None
        if quiescent and not staged:
            self._rows(node_row['id'])
            self._agy_rows(node_row['id'])
            node = self.service.connection(node_row['id'])
            container_name = node_container_name(self.runtime.deployment, node_row['node_key'])
            location = AgyLocation(node_key=node_row['node_key'], account_id=account_id,
                environment_id=row['environment_id'], assignment_revision=assignment['revision'],
                generation=row['generation']).model_dump()
            inspected = node.agy_environment(container_name, location, 'agy-inspect')
            observed = inspected.get('environment') or {}
            if (observed.get('environment_id') != row['environment_id']
                    or observed.get('gateway_account_id') != account_id
                    or observed.get('generation') != row['generation']
                    or observed.get('busy') is not False):
                raise NodeSynchronizationWait('节点 AGY 实际代次或活动仍需收口')
            peer_roles = observed.get('role_status') or {}
            peer_kernel = observed.get('agy_effective_kernel')
            capacity_state = node.agy_environment(container_name, location, 'agy-capacity-state')
            if capacity_state.get('receipt') is not None:
                raise NodeSynchronizationWait('节点 AGY 容量调整尚未收口')
            lease = self.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/lease')
            configuration = self.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config')
            if (lease.get('active') or lease.get('waiting') or lease.get('holders')
                    or lease.get('importing') or lease.get('lease')
                    or configuration.get('credential_state', {}).get('phase') != 'ready'):
                raise NodeSynchronizationWait('节点 AGY 账号许可或凭据操作尚未收口')
        remote = self.service.docker(node_row['id'])
        roles, releases, images = {}, set(), set()
        for role, column in ROLE_COLUMNS.items():
            if not row.get(column):
                continue
            container = remote.containers.get(row[column])
            container.reload()
            expected = {'vibebench.product': 'v3', 'vibebench.deployment': self.runtime.deployment,
                'vibebench.environment': row['environment_id'], 'vibebench.cluster-node': node_row['node_key'],
                'vibebench.role': ROLE_LABELS[role]}
            if any(container.labels.get(key) != value for key, value in expected.items()):
                raise ValueError('远程 AGY 角色实际归属与中央环境不一致')
            if staged and (container.attrs.get('State', {}).get('Running') is not False or container.attrs.get('State', {}).get('Pid') != 0):
                raise NodeSynchronizationWait('已备份节点的 AGY 账号角色重新出现活动')
            if peer_roles is not None and peer_roles.get(role) != container.status:
                raise ValueError('节点 AGY 运行时角色来源与实际容器不一致')
            roles[role] = {'id': container.id, 'state': container.status, 'image_id': container.attrs['Image']}
            releases.add(container.labels.get('vibebench.release'))
            images.add(container.attrs['Image'])
        if roles and (len(roles) != 3 or len(releases) != 1 or len(images) != 1):
            raise ValueError('远程 AGY 三角色来源尚未完整核对')
        if row['state'] not in ('ready', 'stopped'):
            raise ValueError('远程 AGY 环境生命周期仍需对账')
        if not roles and row['state'] != 'stopped':
            raise ValueError('远程 AGY 环境缺少已确认的停止状态')
        release = next(iter(releases)) if releases else None
        origin = None
        if images:
            reference = os.environ['V3_ACCOUNT_IMAGE']
            actual = next(iter(images))
            if saved.get('account_reference') == reference and saved.get('account_image_id') == actual:
                verified = True
            else:
                original = self.service.local_client.images.get(reference)
                key = (node_row['node_key'], reference, actual, original.attrs['Id'])
                if key not in self.image_proofs:
                    self.image_proofs[key] = (actual == original.attrs['Id'] or
                        image_config_digest(remote, actual) == image_config_digest(self.service.local_client, reference))
                verified = self.image_proofs[key]
            if not verified:
                raise ValueError('远程 AGY 账号镜像内容与受信来源不一致')
            origin = {'release': release, 'image_id': actual, 'reference': reference, 'verified': True}
        return {**base, 'node_kind': 'ssh', 'node_id': node_row['id'], 'roles': roles, 'origin': origin, 'blockers': [],
                **({'agy_effective_kernel': peer_kernel} if peer_kernel is not None else {})}

    def platform_status(self, operation_id: str, epoch: str) -> dict:
        """读取同一平台操作的节点备份与同步阶段。:param operation_id: 宿主操作。:param epoch: 原代次。:return: 脱敏进度。"""
        result = []
        for row in self.service.store.list():
            saved = row.get('preparation') or {}
            if row['kind'] != 'ssh' or row.get('removal') or not saved:
                continue
            with self.service.lock:
                running = row['id'] in self.service.install_workers
            entry = {'node_id': row['id'], 'node_key': row['node_key'], 'name': row['name'], 'phase': 'registering',
                'running': running, 'preparation': saved}
            path = self.service.connection(row['id']).private / 'maintenance/current.json'
            if path.exists():
                job = json.loads(path.read_text())
                if job.get('platform_operation') == operation_id and job.get('platform_epoch') == epoch:
                    entry.update(phase=job['phase'], target_release=job['target_release'], job_id=job['job_id'],
                        backup_epoch=job.get('backup_epoch'))
                    if job.get('tui_kernel_restored') or job['phase'] == 'platform_restored':
                        entry['tui_kernel_restored'] = True
            result.append(entry)
        return {'nodes': result}

    def restore_platform_snapshot(self, node_id: int, *, tui_kernel_only: bool = False) -> dict:
        """在原全局门禁下恢复旧组件，原地作业保留当前资料。

        :param node_id: 原节点。
        :param tui_kernel_only: 先恢复内核，由原控制端继续恢复节点程序和账号。
        :return: 原组件健康状态；历史快照作业沿原独立恢复路径。
        """
        row = self.service.store.get(node_id)
        node = self.service.connection(node_id)
        journal = node.private / 'maintenance/current.json'
        job = json.loads(journal.read_text())
        if (job['node_key'] != row['node_key']
                or job['config_sha256'] != hashlib.sha256(row['config_json'].encode()).hexdigest()):
            raise ValueError('节点完整恢复连接归属已变化')
        if job['phase'] == 'platform_restored':
            return {'state': 'prepared', 'release': job['old_release'], 'phase': 'ready'}
        self._check_platform(job)
        if tui_kernel_only and job.get('tui_kernel_restored'):
            return {'state': 'preparing', 'phase': 'restoring', 'target_release': job['old_release']}
        node.observe()
        job.pop('resume_boot_id', None)
        # 每次平台回滚都会全量停止节点所有容器，因此必须无条件重置回滚成功集与失败记录，
        # 避免二次续跑重停第一轮已恢复的账号后又被旧回滚成功集误跳过。
        job['rollback_restored_accounts'] = []
        job['rollback_agy_restored'] = []
        job['rollback_agy_cleared'] = []
        job['account_failures'] = {}
        job['phase'] = 'platform_restoring'
        self._save(job)
        remote = self.service.docker(node_id)
        labels = {'vibebench.product':'v3','vibebench.deployment':self.runtime.deployment,
            'vibebench.cluster-node':row['node_key']}
        containers = remote.containers.list(all=True,filters={'label':[key+'='+value for key,value in labels.items()]})
        programs = remote.containers.list(filters={'label':['vibebench.project-verifier=native','vibebench.node-key='+row['node_key']]})
        if programs:
            raise ValueError('节点完整恢复仍有独立验收实例')
        known = ({item['environment']['environment_id'] for item in job['accounts']}
            | {item['environment']['environment_id'] for item in job.get('agy_accounts', [])})
        known.update(job.get('historical_environments', []))
        for container in containers:
            if (container.labels.get('vibebench.role') == 'node-control' and container.id != job['old_container']
                    and container.name != node_container_name(self.runtime.deployment, row['node_key'])):
                raise ValueError('节点完整恢复存在未知控制组件')
            if container.labels.get('vibebench.role') != 'node-control' and container.labels.get('vibebench.environment') not in known:
                raise ValueError('节点完整恢复存在未知环境角色')
            container.stop(timeout=5)
            container.reload()
            if container.attrs.get('State',{}).get('Running') is not False or container.attrs.get('State',{}).get('Pid') != 0:
                raise ValueError('节点完整恢复尚未确认角色停止')
        self._restore_tui_kernel(node, job)
        if tui_kernel_only:
            job['tui_kernel_restored'] = True
            self._save(job)
            return {'state': 'preparing', 'phase': 'restoring', 'target_release': job['old_release']}
        # 新维护只切回程序并保留当前资料；历史带完整快照的作业继续沿原恢复合同。
        if job.get('data_policy') != 'in_place':
            config = json.loads(row['config_json'])
            root = Path(config['data_root'])
            client = DockerClient(base_url='unix://'+str(node.docker_socket()),version='auto',timeout=None)
            try:
                payload = {'name':root.name,'job_id':job['job_id'],'epoch':job.get('backup_epoch',job['job_id']),
                    'node_key':row['node_key'],'deployment':self.runtime.deployment}
                if not job.get('snapshot_restored'):
                    helper_name = 'flower-node-restore-' + job['job_id'][:24]
                    try:
                        helper = client.containers.get(helper_name)
                        helper.reload()
                        if (helper.labels.get('flower.maintenance.job') != job['job_id']
                                or helper.attrs['Image'] != job['old_image']):
                            raise ValueError('节点原恢复进程归属不一致')
                    except NotFound:
                        helper = client.containers.run(job['old_image'],['-c',RESTORE_NODE_DATA,json.dumps(payload)],entrypoint='python3',
                            name=helper_name,detach=True,network_mode='none',labels={'flower.maintenance.job':job['job_id'], 'vibebench.product':'v3',
                                'vibebench.deployment':self.runtime.deployment, 'vibebench.role':'node-restore'},
                            volumes={str(root.parent):{'bind':'/node-parent','mode':'rw'},job['backup']:{'bind':'/backup','mode':'rw'}})
                    if helper.wait().get('StatusCode') != 0:
                        raise ValueError('节点原恢复进程未通过核验')
                    helper.remove()
                    job['snapshot_restored'] = True
                    job['source_restored'] = []
                    job['agy_source_restored'] = []
                    job['agy_cleared'] = []
                    job['agy_restored'] = []
                    job['restored_accounts'] = []
                    job['rollback_restored_accounts'] = []
                    job['rollback_agy_restored'] = []
                    job['rollback_agy_cleared'] = []
                    job['account_failures'] = {}
                    self._save(job)
            finally:
                client.close()
        name = node_container_name(self.runtime.deployment,row['node_key'])
        try:
            current = remote.containers.get(name)
        except NotFound:
            current = None
        if current is not None and current.attrs['Image'] != job['old_image']:
            current.remove()
            current = None
        try:
            original = remote.containers.get(job['old_container'])
        except NotFound:
            original = current
        if original is None:
            frozen = json.loads((node.private/'maintenance'/(job['job_id']+'-container.json')).read_text())
            original = remote.containers.create(job['old_image'],name=name,command=frozen['Config'].get('Cmd'),
                entrypoint=frozen['Config'].get('Entrypoint'),environment=frozen['Config'].get('Env'),
                user=frozen['Config'].get('User'),hostname=frozen['Config'].get('Hostname'),
                labels=frozen['Config']['Labels'],network=frozen['HostConfig']['NetworkMode'],
                restart_policy=frozen['HostConfig'].get('RestartPolicy'),
                volumes={item['Source']:{'bind':item['Destination'],'mode':'rw' if item.get('RW') else 'ro'}
                    for item in frozen['Mounts'] if item['Type']=='bind'})
        original.reload()
        if original.name != name:
            original.rename(name)
        original.start()
        deadline=time.monotonic()+20
        while True:
            try:
                health=node.agent_health(name)
                if health.get('release')!=job['old_release'] or health.get('node_key')!=job['node_key']:
                    raise ValueError('节点恢复组件身份不一致')
                break
            except Exception:
                if time.monotonic()>=deadline:
                    raise
                time.sleep(.2)
        # 撤销隔离与角色恢复统一在 _restore_accounts 内按单账号隔离执行，避免首个账号撤销失败拖垮其余账号。
        self._restore_accounts(node, name, job, preserve=False)
        if not job['old_running']:
            original.stop(timeout=5)
        job['account_failures'] = {}
        job['phase'] = 'platform_restored'
        self._save(job)
        return {'state': 'prepared', 'release': job['old_release'], 'phase': 'ready'}
