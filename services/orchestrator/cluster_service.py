"""组合节点登记、SSH 身份文件及无模型调用的节点检查。"""
from __future__ import annotations

import json
import hashlib
import hmac
import ipaddress
import logging
import os
import platform
import re
import shutil
import shlex
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from traceback import extract_tb

from docker import DockerClient
from docker.errors import DockerException
from requests.exceptions import ConnectionError as RequestConnectionError, Timeout as RequestTimeout

from account_isolation import ROLE_COLUMNS
from account_runtime import RuntimeBusy, _read_json
from account_update_identity import configured_release, role_release
from cluster_nodes import NodeConfiguration, NodeCreate
from cluster_ssh import NodeSshError, SshNode
from cluster_ssh_proxy import read_proxy_file, validate_proxy_url
from cluster_store import ClusterStore
from proxy_references import url_fingerprint
from task_proxy import ProxySelectionConflict
from cluster_deployment import NodeDeployment, NodeImagePreparationError, node_container_name
from system_update_rollout import (
    local_install_sources,
    read_rollout,
    remote_node_environment_rollout,
    remote_node_rollout,
)
from cluster_synchronization import (
    NodeAccountRestorePartialError,
    NodeCliPreparationError,
    NodeSynchronization,
    NodeSynchronizationWait,
)
from cluster_preparation_files import PreparationFiles, PreparationFileScope
from cluster_removal import NodeRemoval, NodeRemovalError
from cluster_migration_profiles import MigrationProfiles
from cluster_migrations import pristine_target_migration
from cluster_migration_maintenance import paused_migration_record
from cluster_transfer import NodeArchiveTransfer
from cluster_profile_reader import profile_reader_source
from cluster_execution import NodeInspection, NodePreparation, NodeReviewAdmission, NodeTransportInspection
from cluster_owner_node import _stopped
from cluster_transport import NodeTransport, NodeTransports, extract_binding_capabilities
from runtime_files import atomic_json
from runtime_names import account_container_prefix
from system_update_gate import NodeImageFetchPaused, UPDATE_GATE
from cluster_update_gate import maintenance_scope
from system_update_contract import safe_read, strict_json

logger = logging.getLogger(__name__)
_NODE_MAINTENANCE_LIMIT = 8 * 1024 * 1024


def _node_proxy_revision(node_id: int, node_key: str, connection: str, secret: bytes | str) -> str:
    """使用服务密钥对节点身份与当前代理连接签发不可伪造的比较版本。

    :param node_id: 中央节点 ID。
    :param node_key: 节点稳定 32 位十六进制身份。
    :param connection: 当前代理连接 URL 或直连空串。
    :param secret: 长度不少于 32 字节的服务签名密钥。
    :return: 64 位小写十六进制 HMAC-SHA256 摘要。
    """
    key = secret.encode('utf-8') if isinstance(secret, str) else bytes(secret)
    if len(key) < 32:
        raise ValueError('节点代理选择服务尚未配置')
    payload = json.dumps(
        ['node-proxy-v1', node_id, node_key, connection],
        separators=(',', ':'),
        ensure_ascii=False,
    ).encode('utf-8')
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _error_frames(error: BaseException) -> str:
    """提取脱敏的异常栈帧定位，仅保留文件名、行号与函数名以防泄露凭据或私有配置。

    :param error: 已捕获异常对象。
    :return: 逗号分隔的最近 8 层栈帧位置。
    """
    return ','.join(f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}'
        for frame in extract_tb(error.__traceback__)[-8:])


def _matches_upgrade_account_release(journal: dict, node: dict, account_release: str) -> bool:
    """核对已完成的 SSH 节点升级对应的账号镜像版本。

    :param journal: 已核对节点身份和配置的完成记录。
    :param node: 当前节点的配置修订和安装回执。
    :param account_release: 已认证发送器的实际账号镜像版本。
    :return: 已有证据是否对应这次账号换版。
    """
    if 'target_account_release' in journal:
        return journal['target_account_release'] == account_release
    # 旧日志只登记目标控制版本，账号版本由同一节点、同一配置修订的安装回执提供。
    try:
        prepared = strict_json((node.get('preparation_json') or '{}').encode())
    except ValueError:
        return False
    return (prepared.get('state') == 'prepared' and prepared.get('node_id') == journal['node_id']
            and prepared.get('node_key') == journal['node_key']
            and prepared.get('revision') == node['revision'] == journal.get('revision')
            and bool(journal.get('target_release')) and prepared.get('release') == journal['target_release']
            and prepared.get('account_release') == account_release)


def _tui_upgrade_source(journal: dict, account: dict, assignment: dict, environment: str, config_digest: str) -> dict | None:
    if (journal.get('node_key') != assignment['node_key']
            or journal.get('node_id') != assignment['node_id'] or journal.get('config_sha256') != config_digest):
        return None
    fences = journal.get('fences')
    accounts = journal.get('accounts')
    if not isinstance(fences, dict) or not isinstance(accounts, list):
        return None
    source = fences.get(str(account['id']))
    if (not isinstance(source, dict) or source.get('environment_id') != environment
            or source.get('assignment_revision') != assignment['revision']
            or source.get('account_id', account['id']) != account['id']
            or source.get('node_key', assignment['node_key']) != assignment['node_key']
            or source.get('operation_id', journal.get('job_id')) != journal.get('job_id')):
        return None
    for item in accounts:
        original = item.get('account') if isinstance(item, dict) else None
        if (isinstance(original, dict) and original.get('id') == account['id']
                and original.get('cc2api_account_id') == account['cc2api_account_id']):
            return source
    return None


class ClusterService:
    """管理人工登记的执行节点。

    :param store: 中央节点存储。
    :param data: 中央私有数据根。
    :param local_client: 原本机 Docker 客户端。
    :param transport_root: 跨服务共享的私有 socket 根。
    """

    def __init__(self, store: ClusterStore, data: Path, local_client, transport_root: Path) -> None:
        """保存依赖，不启动 SSH 连接。

        :param store: 节点存储。
        :param data: 私有数据根。
        :param local_client: 本机 Docker 客户端。
        :param transport_root: 传输根。
        :return: None。
        """
        self.store, self.data, self.local_client = store, data, local_client
        self.private_root = data / 'cluster-private'
        self.transport_root = transport_root
        self.lock = threading.RLock()
        self.nodes: dict[int, SshNode] = {}
        self.docker_clients: dict[int, DockerClient] = {}
        self.operation_locks: dict[int, threading.Lock] = {}
        self.install_workers: dict[int, threading.Thread] = {}
        self.install_failures: dict[tuple[int, int, str | None], int] = {}
        self.removal_workers: dict[int, threading.Thread] = {}
        self.closing = False
        self.synchronization = None
        self.transports = NodeTransports(store, connection=self.connection, account_admitted=self.node_account_admitted)
        # 线程索引只属于原进程；目标和维护日志保留，后台接入运行时后继续核对。
        for row in self.store.list():
            if not row.get('removal') and (row.get('preparation') or {}).get('state') == 'preparing':
                self.store.save_preparation(row['id'], row['revision'], {**row['preparation'], 'state': 'needs_check',
                    'phase': 'waiting', 'retry_at': time.time(),
                    'target_release': row['preparation'].get('target_release') or os.environ.get('V3_RELEASE'),
                    'reason': '节点同步被重启中断，正在核对原任务'})

    def start_synchronization(self, runtime, gateway, quota, version=None) -> None:
        """接入原运行时后自动核对已托管节点。:param runtime: 原运行时。:param gateway: 原网关。:param quota: 额度身份。:return: None。"""
        self.synchronization = NodeSynchronization(self, runtime, gateway, quota, version)
        self.synchronization.start()

    def wake_synchronization(self) -> None:
        """立即唤醒节点同步后台线程，无需等待固定轮询周期。:return: None。"""
        if self.synchronization is not None and hasattr(self.synchronization, 'wake'):
            self.synchronization.wake()

    def synchronize_nodes(self) -> dict:
        """统一提交当前可信批次的节点同步。:return: 可轮询公开列表。"""
        if self.synchronization is None:
            raise ValueError('节点自动同步尚未初始化')
        return {'items': self.synchronization.synchronize(explicit=True)}

    @contextmanager
    def migration_nodes(self, migration: dict):
        """让原迁移与两端组件切换共享操作锁。

        :param migration: 已冻结的原迁移行。
        :return: 两端组件在本次IO期间保持原程序。
        """
        acquired = []
        try:
            with self.lock:
                locks = [self.operation_locks.setdefault(node_id, threading.Lock())
                    for node_id in sorted({migration['source_node_id'], migration['target_node_id']})]
            for lock in locks:
                if not lock.acquire(blocking=False):
                    raise RuntimeBusy('节点组件正在同步，完成后继续原迁移')
                acquired.append(lock)
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()

    def platform_nodes(self, body: dict) -> dict:
        """执行已认证宿主的同代节点备份或恢复动作。

        :param body: 内部路由已核验的原操作、代次和可信目标。
        :return: 节点维护进度。
        """
        if self.synchronization is None:
            raise ValueError('节点平台维护尚未初始化')
        gate = UPDATE_GATE.state()
        if (gate.get('phase') != 'blocked' or gate.get('operation_id') != body['operation_id']
                or gate.get('epoch') != body['epoch']):
            raise ValueError('节点平台维护归属已变化')
        if body.get('tui_kernel_only') and (body['action'] != 'restore' or body.get('preserve_data')):
            raise ValueError('节点内核恢复只用于原维护内的程序回退')
        if body['action'] == 'prepare':
            if gate.get('target_release') != body['target_release']:
                raise ValueError('节点平台目标与原维护不一致')
            rows = self.store.list()
            if any(row.get('removal') for row in rows):
                raise ValueError('节点移除尚未完成，请先收口原移除操作')
            for row in rows:
                saved = row.get('preparation') or {}
                if row['kind'] != 'ssh' or not (saved.get('release') or saved.get('current_release')):
                    continue
                path = self.connection(row['id']).private / 'maintenance/current.json'
                if path.exists():
                    job = json.loads(path.read_text())
                    if (job.get('platform_operation') == body['operation_id'] and job.get('platform_epoch') == body['epoch']
                            and job.get('phase') == 'backed_up'):
                        continue
                installer = NodeDeployment(self, os.environ.get('V3_DEPLOYMENT_ID', ''), body['control_release'] or body['target_release'],
                    body['control_image'], body['account_image'], account_release=body['account_release'])
                self.prepare_node(row['id'], row['revision'], automatic=True, installer_override=installer,
                    maintenance={'operation_id': body['operation_id'], 'epoch': body['epoch']}, stage_only=True)
        elif body['action'] == 'cancel-preparation':
            self.synchronization.cancelled_platforms.add((body['operation_id'], body['epoch']))
        elif body['action'] == 'resume':
            if (gate.get('target_release') != body['target_release']
                    or os.environ.get('V3_RELEASE') != body['control_release']):
                raise ValueError('节点恢复中央来源与原宿主选择不一致')
            for row in self.store.list():
                if row['kind'] != 'ssh' or row.get('removal'):
                    continue
                path = self.connection(row['id']).private / 'maintenance/current.json'
                if not path.exists():
                    continue
                job = json.loads(path.read_text())
                if job.get('platform_operation') == body['operation_id'] and job.get('platform_epoch') == body['epoch']:
                    job['resume_boot_id'] = self.synchronization.boot_id
                    atomic_json(path, job)
            self.synchronization.synchronize()
        elif body['action'] == 'restore':
            status = self.synchronization.platform_status(body['operation_id'], body['epoch'])
            if body.get('tui_kernel_only'):
                self.synchronization.cancelled_platforms.add((body['operation_id'], body['epoch']))
            for item in status['nodes']:
                if item['phase'] != 'registering' and (not body.get('tui_kernel_only') or not item.get('tui_kernel_restored')):
                    self._start_platform_restore(item['node_id'], body)
        elif body['action'] == 'rollback':
            status = self.synchronization.platform_status(body['operation_id'], body['epoch'])
            if any(item['running'] for item in status['nodes']):
                raise ValueError('节点备份仍在收口，请等待原作业结束')
            for item in status['nodes']:
                if item['phase'] == 'registering':
                    row = self.store.get(item['node_id'])
                    current = json.loads(row['preparation_json']) if row['preparation_json'] else {}
                    original = current.get('original_preparation') or {'state': 'needs_check', 'reason': '准备已取消，请核对原组件'}
                    self.store.save_preparation(item['node_id'], row['revision'], original)
                    continue
                self.synchronization.recover_original(item['node_id'])
                row = self.store.get(item['node_id'])
                job = json.loads((self.connection(item['node_id']).private / 'maintenance/current.json').read_text())
                self.store.save_preparation(item['node_id'], row['revision'], {'state': 'prepared',
                    'release': job['old_release'], 'phase': 'ready'})
        elif body['action'] != 'status':
            raise ValueError('节点平台维护动作无效')
        return self.synchronization.platform_status(body['operation_id'], body['epoch'])

    def _start_platform_restore(self, node_id: int, body: dict) -> None:
        row = self.store.get(node_id)
        node = self.connection(node_id)
        job = json.loads((node.private / 'maintenance/current.json').read_text())
        if job.get('platform_operation') != body['operation_id'] or job.get('platform_epoch') != body['epoch']:
            raise ValueError('节点恢复不属于原宿主操作')
        if job['phase'] == 'platform_restored':
            return
        with self.lock:
            if self.closing:
                raise RuntimeError('节点服务正在关闭')
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
            if not lock.acquire(blocking=False):
                return
        activity = None
        try:
            activity = UPDATE_GATE.reserve_maintenance('cluster-node-restore:' + str(node_id), body['operation_id'], body['epoch'])
            self.store.save_preparation(node_id, row['revision'], {'state': 'preparing', 'phase': 'restoring',
                'target_release': os.environ.get('V3_RELEASE')})
            worker = threading.Thread(target=self._restore_platform_node, args=(row, dict(body), lock, activity),
                name='cluster-node-restore', daemon=True)
            with self.lock:
                self.install_workers[node_id] = worker
                worker.start()
        except BaseException:
            with self.lock:
                self.install_workers.pop(node_id, None)
            UPDATE_GATE.release_reserved(activity)
            lock.release()
            raise

    def _restore_platform_node(self, row: dict, body: dict, lock, activity) -> None:
        try:
            with UPDATE_GATE.continue_reserved(activity), maintenance_scope(body):
                if body.get('preserve_data'):
                    node = self.connection(row['id'])
                    path = node.private / 'maintenance/current.json'
                    job = json.loads(path.read_text())
                    if not job.get('late_restore'):
                        atomic_json(node.private / 'maintenance' / (job['job_id'] + '-previous.json'), job)
                        path.unlink()
                    installer = NodeDeployment(self, os.environ['V3_DEPLOYMENT_ID'], os.environ['V3_RELEASE'],
                        os.environ['V3_CONTROL_IMAGE'], os.environ['V3_ACCOUNT_IMAGE'], account_release=os.environ.get('V3_ACCOUNT_RELEASE'))
                    result = self.synchronization.install(installer, row['id'], row['revision'],
                        maintenance={'operation_id': body['operation_id'], 'epoch': body['epoch']}, late_restore=True)
                    job = json.loads(path.read_text())
                    job['phase'] = 'platform_restored'
                    atomic_json(path, job)
                else:
                    result = self.synchronization.restore_platform_snapshot(row['id'],
                        **({'tui_kernel_only': True} if body.get('tui_kernel_only') else {}))
                if not self.store.save_preparation(row['id'], row['revision'], result):
                    raise ValueError('节点恢复期间配置已变化')
        except (NodeSshError, RequestConnectionError, RequestTimeout):
            self.store.save_preparation(row['id'], row['revision'], {'state': 'preparing', 'phase': 'waiting',
                'retry_at': time.time() + 15, 'reason': '节点恢复连接中断，正在等待原连接恢复'})
        except Exception:
            self.store.save_preparation(row['id'], row['revision'], {'state': 'failed', 'phase': 'needs_check',
                'reason': '节点恢复尚未完整核验，原维护记录和当前资料已保留，请恢复原平台操作'})
        finally:
            UPDATE_GATE.release_reserved(activity)
            with self.lock:
                self.install_workers.pop(row['id'], None)
            lock.release()

    def register(self, request: NodeCreate) -> dict:
        """保存管理员已确认主机公钥的 SSH 节点。

        :param request: 配置、只写认证材料与可选代理连接。
        :return: 新节点公开投影。
        """
        config = NodeConfiguration.model_validate(
            request.model_dump(exclude={'private_key', 'password', 'proxy_connection'}))
        node_key = uuid.uuid4().hex
        node = SshNode(node_key, config, self.private_root, self.transport_root)
        try:
            if request.auth_method == 'password':
                node.save_password(request.password)
            else:
                node.save_identity(request.private_key)
            if request.proxy_connection:
                node.save_proxy(request.proxy_connection)
            result = self.store.create(node_key, config)
        except Exception:
            # 登记失败只清理本次随机身份及代理文件，不能触碰已有节点或远程环境。
            node.remove_identity()
            raise
        with self.lock:
            self.nodes[result['id']] = node
        return result

    def _read_proxy_for_key(self, node_key: str) -> str | None:
        """按节点稳定身份安全读取其私有代理配置。

        :param node_key: 32 位小写十六进制节点身份。
        :return: 校验后的代理 URL；直连返回 None。
        """
        if not re.fullmatch('[a-f0-9]{32}', node_key):
            raise ValueError('SSH 节点身份无效')
        return read_proxy_file(self.private_root / node_key / 'proxy', missing_ok=True, require_private_parent=True)

    def _write_proxy_for_node(self, row: dict, connection: str) -> None:
        """原子更新或删除指定 SSH 节点的私有代理文件。

        :param row: 数据库中的 SSH 节点记录。
        :param connection: 目标代理 URL；空串表示删除代理文件恢复直连。
        :return: None。
        """
        config = NodeConfiguration.model_validate(json.loads(row['config_json']))
        writer = SshNode(row['node_key'], config, self.private_root, self.transport_root)
        if connection:
            writer.save_proxy(connection)
        else:
            writer.remove_proxy()

    def _has_unfinished_maintenance(self, node_key: str) -> bool:
        """检查节点是否存在尚未收口的平台维护日志。

        :param node_key: 32 位小写十六进制节点身份。
        :return: True 表示存在未收口或损坏的维护记录。
        """
        journal = self.private_root / node_key / 'maintenance/current.json'
        if not journal.exists():
            return False
        try:
            phase = json.loads(journal.read_text()).get('phase')
        except (ValueError, OSError):
            return True
        return phase not in ('completed', 'rolled_back', 'platform_restored')

    def _invalidate_node_connections(self, node_id: int) -> None:
        """安全断开旧 SSH 控制连接、隧道与中继登记，保留远端运行容器供后续请求按新代理自动重建。

        :param node_id: 中央节点 ID。
        :return: None。
        """
        # 在 self.lock 下弹出并关闭旧 DockerClient 与 SshNode（与 close()/docker() 同锁序），
        # 防止新连接在旧进程收口期间被提前创建后遭到误删本地 socket。
        with self.lock:
            old_client = self.docker_clients.pop(node_id, None)
            old_node = self.nodes.pop(node_id, None)
            if old_client is not None:
                try:
                    old_client.close()
                except Exception:
                    pass
            if old_node is not None:
                old_node.close()
        # 仅摘除该节点的静态中继登记，不改动 active/account_active 计数器也不触碰远端容器；
        # 后续请求命中 503 before-send 后会走 existing_remote_transport 按新代理热重建隧道。
        with self.transports.lock:
            stale_keys = [key for key, entry in self.transports.entries.items() if entry.node_id == node_id]
            for key in stale_keys:
                self.transports.entries.pop(key, None)

    def read_node_proxy(self, node_id: int) -> str | None:
        """读取单个未删除节点的代理连接 URL，本机节点返回 None。

        :param node_id: 中央节点 ID。
        :return: 代理连接 URL 或 None。
        """
        row = self.store.get(node_id)
        if row['kind'] != 'ssh':
            return None
        return self._read_proxy_for_key(row['node_key'])

    def list_node_proxies(self) -> tuple[list[dict], bool]:
        """遍历所有未删除 SSH 节点读取私有代理配置，任意损坏或权限异常均 fail-closed 标记不完整。

        :return: (节点代理快照列表, 完整性标志)。
        """
        connection = self.store.database()
        try:
            rows = connection.execute(
                "SELECT id,node_key,name,enabled FROM cluster_nodes WHERE kind='ssh' AND deleted_at IS NULL ORDER BY id"
            ).fetchall()
        finally:
            connection.close()
        items: list[dict] = []
        complete = True
        for raw in rows:
            row = dict(raw)
            try:
                proxy_url = self._read_proxy_for_key(row['node_key'])
                fingerprint = url_fingerprint(proxy_url) if proxy_url else None
            except (ValueError, OSError, UnicodeError):
                complete = False
                continue
            items.append({
                'node_id': row['id'],
                'node_key': row['node_key'],
                'name': row['name'],
                'enabled': bool(row['enabled']),
                'connection': proxy_url or '',
                'fingerprint': fingerprint,
            })
        return items, complete

    def get_proxy_selection(self, node_id: int, secret: bytes | str) -> dict:
        """读取 SSH 节点当前代理选择快照并签发 HMAC 比较版本。

        :param node_id: 中央节点 ID。
        :param secret: 服务签名密钥（不少于 32 字节）。
        :return: 包含 node_id、name、selection_revision、connection 的内部快照。
        """
        try:
            row = self.store.get(node_id)
        except ValueError:
            raise LookupError('节点不存在') from None
        try:
            preparation = json.loads(row.get('preparation_json') or '{}')
        except (ValueError, TypeError):
            preparation = {}
        if row['kind'] != 'ssh' or preparation.get('removal'):
            raise ValueError('local_or_removing')
        raw = self._read_proxy_for_key(row['node_key'])
        connection = raw or ''
        return {
            'node_id': row['id'],
            'name': row['name'],
            'selection_revision': _node_proxy_revision(row['id'], row['node_key'], connection, secret),
            'connection': connection,
        }

    def set_proxy_selection(self, node_id: int, selection_revision: str, connection: str, secret: bytes | str) -> dict:
        """在节点操作锁内校验比较版本并切换 SSH 节点代理，同时安全断开旧连接与隧道。

        :param node_id: 中央节点 ID。
        :param selection_revision: 读取快照时签发的 64 位十六进制版本。
        :param connection: 直连空字符串或有效代理 URL。
        :param secret: 服务签名密钥（不少于 32 字节）。
        :return: 切换后的最新内部快照。
        """
        if not isinstance(selection_revision, str) or not re.fullmatch(r'[a-f0-9]{64}', selection_revision):
            raise ProxySelectionConflict('节点代理版本格式无效', 'changed')
        if not isinstance(connection, str):
            raise ValueError('代理连接无效')
        if connection != '':
            validate_proxy_url(connection)
        # 提前校验签名密钥，避免在锁内因密钥缺失才失败。
        _node_proxy_revision(0, '0' * 32, '', secret)
        with self.lock:
            if self.closing:
                raise ProxySelectionConflict('节点服务正在关闭，请稍后重试', 'busy')
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise ProxySelectionConflict('节点正在执行安装、迁移或维护操作，请稍后重试', 'busy')
        try:
            try:
                row = self.store.get(node_id)
            except ValueError:
                raise LookupError('节点不存在') from None
            try:
                preparation = json.loads(row.get('preparation_json') or '{}')
            except (ValueError, TypeError):
                raise ProxySelectionConflict('节点维护状态需要核对，请稍后重试', 'busy') from None
            if row['kind'] != 'ssh' or preparation.get('removal'):
                raise ProxySelectionConflict('本机节点或移除中的节点不支持切换代理', 'unsupported')
            if preparation.get('state') == 'preparing' or self._has_unfinished_maintenance(row['node_key']):
                raise ProxySelectionConflict('节点维护或安装尚未结束，请等待完成后再切换代理', 'busy')
            current_raw = self._read_proxy_for_key(row['node_key'])
            current_connection = current_raw or ''
            expected = _node_proxy_revision(row['id'], row['node_key'], current_connection, secret)
            if not hmac.compare_digest(expected, selection_revision):
                raise ProxySelectionConflict('节点代理配置已变化，请重新读取后再切换', 'changed')
            if current_connection != connection:
                self._write_proxy_for_node(row, connection)
                self._invalidate_node_connections(node_id)
            return {
                'node_id': row['id'],
                'name': row['name'],
                'selection_revision': _node_proxy_revision(row['id'], row['node_key'], connection, secret),
                'connection': connection,
            }
        finally:
            lock.release()

    def synchronize_node_proxy(self, node_id: int, source_fingerprint: str, destination: str) -> dict:
        """供代理目录同步调用：在非阻塞节点操作锁内按原连接摘要幂等更新节点代理。

        :param node_id: 中央节点 ID。
        :param source_fingerprint: 64 位原连接 SHA256 摘要。
        :param destination: 经校验的新代理 URL。
        :return: {'complete': True} 表示已完成或无需再同步；{'complete': False} 表示忙碌待重试。
        """
        if not isinstance(source_fingerprint, str) or not re.fullmatch(r'[a-f0-9]{64}', source_fingerprint):
            raise ValueError('同步原摘要无效')
        validate_proxy_url(destination)
        with self.lock:
            if self.closing:
                return {'complete': False}
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return {'complete': False}
        try:
            try:
                row = self.store.get(node_id)
            except ValueError:
                return {'complete': True}
            if row['kind'] != 'ssh':
                return {'complete': True}
            try:
                preparation = json.loads(row.get('preparation_json') or '{}')
            except (ValueError, TypeError):
                return {'complete': False}
            if preparation.get('removal') or preparation.get('state') == 'preparing' or self._has_unfinished_maintenance(row['node_key']):
                return {'complete': False}
            current_raw = self._read_proxy_for_key(row['node_key'])
            current_fingerprint = url_fingerprint(current_raw) if current_raw else None
            if current_fingerprint != source_fingerprint:
                # 用户已改为其他代理/直连或此前同步已落盘，直接视为完成以保证幂等。
                return {'complete': True}
            if current_raw != destination:
                self._write_proxy_for_node(row, destination)
                self._invalidate_node_connections(node_id)
            return {'complete': True}
        finally:
            lock.release()

    def connection(self, node_id: int) -> SshNode:
        """解析内部 SSH 连接对象，不向浏览器公开。

        :param node_id: 已登记 SSH 节点。
        :return: 固定主机身份的连接管理器。
        """
        row = self.store.get(node_id)
        if row['kind'] != 'ssh':
            raise ValueError('本机节点使用原本地执行通道')
        with self.lock:
            if node_id not in self.nodes:
                config = NodeConfiguration.model_validate(json.loads(row['config_json']))
                self.nodes[node_id] = SshNode(row['node_key'], config, self.private_root, self.transport_root)
            return self.nodes[node_id]

    def node_kernel_operation(self, node_id: int, operation: str, body: dict) -> dict:
        """沿已有节点安装锁执行内核目录操作。@param node_id 登记节点。@param operation 固定内核操作。@param body 私有输入。@return 节点实际回执。"""
        from tui_kernel_control import KERNEL_OPERATIONS
        if operation not in KERNEL_OPERATIONS:
            raise ValueError('节点内核操作无效')
        with self.lock:
            if self.closing:
                raise ValueError('节点服务正在关闭')
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise ValueError('节点维护操作进行中')
        try:
            # 节点移除、换批都会重建或清理相同数据根，取得原节点锁后再确认目标归属。
            row = self.store.get(node_id)
            if row['kind'] != 'ssh' or json.loads(row['preparation_json'] or '{}').get('removal'):
                raise ValueError('目标执行节点已变化或进入移除流程')
            key, deployment = row['node_key'], os.environ['V3_DEPLOYMENT_ID']
            payload = {**body, 'deployment': deployment, 'node_key': key}
            receipt = self.connection(node_id).execution_environment(node_container_name(deployment, key), payload, operation)
            return {**receipt['kernel'], 'node_key': key}
        finally:
            lock.release()

    def draft_node(self, *, environment_id: str | None=None, name: str | None=None) -> dict | None:
        """按中央记录识别未提交草稿的冻结节点，初始化标记继续关闭本机回退。

        :param environment_id: 原环境ID；环境查询优先使用此身份。
        :param name: 首次本机准入仅持有的原名称。
        :return: 无秘密的节点位置和草稿阶段；明确本机为None。
        """
        column,value=('environment_id',environment_id) if environment_id is not None else ('name',name)
        connection=self.store.database()
        try:
            tables={row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('account_environments','node_login_drafts')")}
            if 'account_environments' not in tables:
                return None
            environment=connection.execute('SELECT environment_id,name FROM account_environments WHERE '+column+'=?',(value,)).fetchone()
            if environment is None:
                return None
            if 'node_login_drafts' in tables:
                placement=connection.execute('SELECT node_id,phase FROM node_login_drafts WHERE environment_id=?',
                    (environment['environment_id'],)).fetchone()
            else:
                placement=None
            if placement is None:
                if not re.fullmatch('[a-f0-9]{32}',environment['environment_id']):
                    raise ValueError('原草稿环境身份需要核对')
                path=self.data/'login-drafts'/(environment['environment_id']+'.json')
                try:
                    marker=strict_json(safe_read(path,16384,private=True),16384)
                except FileNotFoundError:
                    return None
                if not isinstance(marker,dict) or marker.get('environment_id')!=environment['environment_id'] or marker.get('name')!=environment['name']:
                    raise ValueError('原草稿位置标记需要核对')
                if marker.get('node_id') is None:
                    return None
                if type(marker['node_id']) is not int or marker['node_id']<=0:
                    raise ValueError('原草稿节点身份需要核对')
                placement={'node_id':marker['node_id'],'phase':'reconcile'}
            node=connection.execute("SELECT node_key,name,enabled,kind FROM cluster_nodes WHERE id=? AND deleted_at IS NULL",
                (placement['node_id'],)).fetchone()
            if node is None or node['kind']!='ssh':
                raise ValueError('原草稿冻结节点需要核对')
            return {'node_id':placement['node_id'],'node_key':node['node_key'],'node_name':node['name'],
                'kind':node['kind'],'enabled':bool(node['enabled']),'phase':placement['phase']}
        finally:
            connection.close()

    def admit_local(self, account: dict, *, allow_node_drain: bool = False) -> None:
        """在本机执行准入时重新核对人工归属和节点接单状态。

        :param account: 当前编排账号或尚未提交的登录草稿。
        :param allow_node_drain: 只读原工具回执使用的 sender 绑定。
        :return: None，暂停或远程归属返回可顺延的准入拒绝。
        """
        if account.get('id') is None:
            if self.draft_node(name=account['name']) is not None:
                raise RuntimeBusy('登录草稿归属远程节点，请通过原节点继续操作')
            local = next(item for item in self.store.list() if item['kind'] == 'local')
            if not local['enabled']:
                raise RuntimeBusy('本机节点已暂停接单，请恢复接单后重试')
            return
        assignment = self.store.assignment(account['id'])
        draining = (allow_node_drain and assignment['phase'] in ('maintenance', 'reconcile')
            and self.store.cc_draining(account['id'], assignment['revision']))
        if not draining and (not assignment['enabled'] or assignment['phase'] != 'ready'):
            raise RuntimeBusy('账号所属节点已暂停接单或正在维护，请稍后重试')
        if assignment['kind'] != 'local':
            raise RuntimeBusy('账号归属远程节点，请通过所属节点的执行通道操作')

    def owns_local(self, row: dict) -> bool:
        """为本机恢复与文件访问判定环境归属。

        :param row: 环境数据库行。
        :return: 已登记本机环境、本机草稿及已核验的旧孤立停止环境为 True，异常归属为 False。
        """
        if row.get('account_id') is None:
            try:
                connection = self.store.database()
                try:
                    agy = connection.execute('SELECT p.gateway_account_id FROM platform_api_environments p '
                        'WHERE p.environment_id=?', (row['environment_id'],)).fetchone() if self.store.has_agy_nodes(connection) else None
                finally:
                    connection.close()
                if agy is not None:
                    assignment = self.store.agy_assignment(agy['gateway_account_id'])
                    return assignment['kind'] == 'local' and assignment['node_key'] == 'local'
                return self.draft_node(environment_id=row['environment_id']) is None
            except Exception:
                return False
        connection = self.store.database()
        try:
            # 维护归属沿持久分配读取，软删除账号仍须核验原环境；新工作准入继续使用有效账号查询。
            assignment = connection.execute('SELECT n.kind,n.node_key,n.deleted_at FROM account_node_assignments b '
                'LEFT JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=?', (row['account_id'],)).fetchone()
            if assignment is not None:
                return assignment['kind'] == 'local' and assignment['node_key'] == 'local' and assignment['deleted_at'] is None
            if connection.execute('SELECT 1 FROM accounts WHERE id=?', (row['account_id'],)).fetchone():
                return False
            identifier = row['environment_id']
            if not re.fullmatch('[a-f0-9]{32}', identifier):
                return False
            stored = connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (identifier,)).fetchone()
            if (stored is None or stored['account_id'] != row['account_id'] or stored['state'] not in ('stopped', 'retired')
                    or any(stored[column] for column in ROLE_COLUMNS.values())):
                return False
            # 集群前已删除账号的空环境可以维护；任何节点历史都要求沿原归属对账。
            if (connection.execute('SELECT 1 FROM node_executions WHERE account_id=? OR environment_id=? LIMIT 1',
                    (row['account_id'], identifier)).fetchone()
                    or connection.execute('SELECT 1 FROM node_migrations WHERE account_id=? LIMIT 1', (row['account_id'],)).fetchone()
                    or connection.execute('SELECT 1 FROM node_login_drafts WHERE environment_id=? LIMIT 1', (identifier,)).fetchone()
                    or not connection.execute("SELECT 1 FROM cluster_nodes WHERE node_key='local' AND kind='local' AND deleted_at IS NULL").fetchone()):
                return False
        finally:
            connection.close()
        root = self.data / 'environments' / identifier
        if root.is_symlink() or (root / 'runtime').is_symlink():
            return False
        return not any(path.exists() or path.is_symlink() for path in
            (root / 'runtime' / name for name in ('node-assignment.json', 'node-fence.json', 'node-migration-target.json')))

    def docker(self, node_id: int) -> DockerClient:
        """通过 SSH Unix 隧道取得对应节点的 Docker SDK 客户端。

        :param node_id: 固定节点身份。
        :return: 本机原客户端或严格主机认证后的远程客户端。
        """
        row = self.store.get(node_id)
        if row['kind'] == 'local':
            return self.local_client
        with self.lock:
            node = self.connection(node_id)
            was_alive = node_id in self.docker_clients and node.tunnel_alive('docker')
            path = node.docker_socket()
            if not was_alive:
                client = self.docker_clients.pop(node_id, None)
                if client is not None:
                    client.close()
                self.docker_clients[node_id] = DockerClient(base_url='unix://' + str(path), version='auto', timeout=15)
            return self.docker_clients[node_id]

    def _reset_docker_tunnel(self, node_id: int, pid: int | None = None) -> None:
        """丢弃节点连接池并定向失效失败隧道。:param node_id: 节点。:param pid: 失败隧道进程号。:return: 无。"""
        with self.lock:
            node = self.nodes.get(node_id)
            client = self.docker_clients.pop(node_id, None)
        if client is not None:
            client.close()
        if node is not None:
            target_pid = pid if pid is not None else node.tunnel_pid('docker')
            node.invalidate_tunnel('docker', pid=target_pid)

    def build_preparation(self, account: dict, row: dict, node_key: str, revision: int,
                          runtime, gateway, quota_identity: str, *, cli_only: bool = False, login_sid: str | None = None, profile_sink=None) -> NodePreparation:
        """为当前账号构造有限节点准备投影，保留原凭据所有权。

        :param account: 中央身份锁内的账号。
        :param row: 冻结的环境元数据。
        :param node_key: 目标节点。
        :param revision: 目标分配版本。
        :param runtime: 中央profile归属。
        :param gateway: 唯一受信网关。
        :param quota_identity: 冻结额度身份。
        :param cli_only: 独立账号只准备原CLI布局。
        :param login_sid: 原已有账号明确登录SID；只准备CLI且保留原绑定。
        :param profile_sink: 迁移专用私有文件接收器。
        :return: 可经私有SSH入口传递的准备输入。
        """
        name = account.get('name')
        if (not isinstance(name, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,128}', name)
                or account.get('profile_path') != 'profiles/' + name):
            raise ValueError('远程账号 profile 归属无效')
        remote_id = account.get('cc2api_account_id')
        if not (remote_id is None and cli_only or type(remote_id) is int and remote_id > 0):
            raise ValueError('发送器准备需要已绑定的网关账号身份')
        configuration = gateway._request('GET', f'/admin/runtime/accounts/{remote_id}/config') if remote_id is not None else {}
        files = {}
        profile = runtime.data / 'profiles' / name
        for filename in ('.credentials.json', '.claude.json', 'settings.json'):
            path = profile / filename
            if path.exists() or path.is_symlink():
                value = _read_json(path)
                if not isinstance(value, dict):
                    raise ValueError('节点profile配置必须为JSON对象')
                if filename == '.credentials.json' and remote_id is not None:
                    oauth = value.get('claudeAiOauth')
                    if isinstance(oauth, dict):
                        # 中央拥有刷新权，准备节点只需当前AT，避免将RT带入跨机执行投影。
                        oauth.pop('refreshToken', None)
                content = json.dumps(value, ensure_ascii=False)
                if profile_sink is not None:
                    profile_sink(filename, content)
                else:
                    files[filename] = content
        return NodePreparation(node_key=node_key, assignment_revision=revision, account=account, environment=row,
            gateway_config=configuration, quota_identity=quota_identity, profile_files=files, cli_only=cli_only,login_sid=login_sid)

    def deliver_preparation(self, node_id: int, container: str, preparation: NodePreparation, *, operation_id: str | None = None) -> dict:
        """为大profile选择私有文件通路，小控制投影保留原快速入口。

        :param node_id: 固定节点。
        :param container: 原控制组件。
        :param preparation: 已按凭据所有权过滤的原投影。
        :param operation_id: 可选的原维护操作。
        :return: 原节点准备回执。
        """
        node = self.connection(node_id)
        if sum(len(value.encode()) for value in preparation.profile_files.values()) <= 1024 * 1024:
            return node.prepare_environment(container, preparation.model_dump())
        operation_id = operation_id or uuid.uuid4().hex
        profiles = MigrationProfiles(self.data, operation_id)
        for name, content in preparation.profile_files.items():
            profiles.save(name, content)
        scope = PreparationFileScope(operation_id=operation_id, node_key=preparation.node_key,
            account_id=preparation.account['id'], environment_id=preparation.environment['environment_id'],
            assignment_revision=preparation.assignment_revision, generation=preparation.environment['generation'])
        request = PreparationFiles(scope=scope, preparation=preparation.model_copy(update={'profile_files': {}}), profiles=profiles.references)
        capability = self.preparation_capabilities(node_id, container)
        if capability['files']:
            node.migration_environment(container, request.model_dump(), 'stage-preparation-files')
        else:
            self._legacy_file_preparation(node, container, request, stage=True)
        transfer = NodeArchiveTransfer(node.docker_socket(), self.docker(node_id).api._version, container)
        for reference in profiles.references.values():
            transfer.upload_preparation_profile(operation_id, scope.account_id, profiles.path(reference), reference.sha256, reference.bytes)
        if capability['files']:
            return node.migration_environment(container, request.model_dump(), 'prepare-files')
        return self._legacy_file_preparation(node, container, request, stage=False)

    def preparation_capabilities(self, node_id: int, container: str) -> dict:
        """只读识别已核对控制镜像中的维护能力。:param node_id: 原节点。:param container: 精确组件。:return: 固定能力。"""
        script = ('import importlib.util,json;print(json.dumps({'
            '"files":importlib.util.find_spec("cluster_preparation_files") is not None,'
            '"restart":importlib.util.find_spec("cluster_restart") is not None}))')
        result = json.loads(self.connection(node_id)._command(shlex.join(['docker', 'exec', container, 'python3', '-c', script]),
            timeout=15, maximum_output=1024))
        if set(result) != {'files', 'restart'} or any(type(value) is not bool for value in result.values()):
            raise ValueError('节点维护能力回执无效')
        return result

    def _legacy_file_preparation(self, node, container, request: PreparationFiles, *, stage: bool) -> dict:
        # 历史端沿其原类型、锁和准备方法执行；固定适配只替代文件承载，不放宽归属或生命周期核验。
        modules = [(name, Path(__file__).with_name(name + '.py').read_text())
            for name in ('cluster_migration_profiles', 'cluster_preparation_files')]
        source = profile_reader_source() + 'import sys,types\n'
        for name, code in modules:
            source += ('m=types.ModuleType(' + repr(name) + ');sys.modules[m.__name__]=m;exec(' + repr(code) + ',m.__dict__)\n')
        footer = ('\nimport json,os,sys;from pathlib import Path;from docker import DockerClient;'
            'from cluster_execution import NodeExecution;'
            'from cluster_preparation_files import PreparationFiles,stage_preparation_files,prepare_from_files;'
            'assert os.environ["V3_ROLE"]=="node-control";'
            'client=DockerClient.from_env();'
            'executor=NodeExecution(Path(os.environ["BENCH_DATA"]),Path(os.environ["HOST_BENCH_DATA"]),'
            'os.environ["V3_NODE_KEY"],os.environ["V3_DEPLOYMENT_ID"],client);'
            'request=PreparationFiles.model_validate(json.load(sys.stdin));'
            'result=' + ('stage_preparation_files' if stage else 'prepare_from_files') + '(executor,request);'
            'print(json.dumps(result));client.close()')
        result = json.loads(node._command(shlex.join(['docker', 'exec', '-i', container, 'python3', '-c', source + footer]),
            data=request.model_dump_json().encode(), timeout=20 if stage else None, maximum_output=4 * 1024 * 1024))
        if result.get('protocol') != 1 or result.get('node_key') != request.scope.node_key:
            raise ValueError('历史节点准备回执身份不一致')
        return result

    def prepare_remote(self, account: dict, runtime, gateway, quota_identity: str, *, prepare_tui: bool = False) -> dict:
        """准备人工归属的远程环境并发布受限中央转发绑定。

        :param account: 当前中央账号快照。
        :param runtime: 原中央环境登记器。
        :param gateway: 中央受信网关客户端。
        :param quota_identity: 本次冻结额度身份。
        :param prepare_tui: 当前受信网关请求准备交互 CLI。
        :return: 仅供网关消费的私有发送器绑定。
        """
        return self._prepare_remote(account, runtime, gateway, quota_identity, cli_only=False, prepare_tui=prepare_tui)

    def _remote_transport_endpoint(self, runtime, node_key: str, environment_id: str, revision: int) -> str:
        base = os.environ.get('V3_RUNTIME_URL', 'http://orchestrator:8000').rstrip('/')
        deployment_key = hashlib.sha256(runtime.deployment.encode()).hexdigest()[:12]
        return f"{base}/cluster-transports/v2/{deployment_key}/{node_key}/{environment_id}/{revision}"

    def existing_remote_transport(self, account: dict, runtime, *, allow_previous_release: bool = False) -> dict | None:
        """投影原已核对中继。@param account 固定绑定账号。@param runtime 权威环境。
        @param allow_previous_release 网关将比对已登记回执的完整旧绑定。@return 不唤醒的绑定。
        """
        assignment = self.store.assignment(account['id'])
        if assignment['kind'] != 'ssh':
            return None
        connection = self.store.database()
        try:
            row = connection.execute("SELECT environment_id,generation FROM account_environments WHERE account_id=? "
                "AND state IN ('ready','cli_reconcile')", (account['id'],)).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        remote_env = remote_node_environment_rollout(runtime, assignment['node_key'], row['environment_id'])
        allowed_prev_release = (
            remote_env.get('release_id')
            if isinstance(remote_env, dict)
            and remote_env.get('kind') == 'claude'
            and remote_env.get('gateway_account_id') == account['cc2api_account_id']
            and remote_env.get('generation') == row['generation']
            else None
        )
        scope = (assignment['node_key'], row['environment_id'], assignment['revision'],
            row['generation'], account['cc2api_account_id'])
        entry = self.transports.existing_cc(*scope)
        if entry is None:
            node = self.connection(assignment['node_id'])
            # 仅在传输登记启用 SSH 存活检查时尝试按原目标热重建，兼容无连接桩测试。
            if self.transports.connection is not None and node.ensure_tunnel(row['environment_id']) is not None:
                entry = self.transports.existing_cc(*scope)
            if entry is None:
                # 中央重启只丢失中继登记；从原节点读取当前运行绑定并重建同一条隧道。
                request = NodeTransportInspection(node_key=assignment['node_key'], account_id=account['id'],
                    environment_id=row['environment_id'], assignment_revision=assignment['revision'],
                    version='2.1.293', transport_gateway_account=account['cc2api_account_id'])
                peer = node.prepare_environment(node_container_name(runtime.deployment, assignment['node_key']),
                    request.model_dump(exclude_none=True), inspect=True)
                if (peer.get('protocol') != 1 or peer.get('node_key') != assignment['node_key']
                        or peer.get('assignment_revision') != assignment['revision']):
                    raise ValueError('远程节点只读绑定回执归属不一致')
                binding = peer.get('binding')
                if binding is None:
                    return None
                release_ok = (
                    allow_previous_release
                    or binding['release_id'] == configured_release(runtime)
                    or (allowed_prev_release is not None and binding['release_id'] == allowed_prev_release)
                )
                if (binding.get('account_id') != account['cc2api_account_id']
                        or binding.get('environment_id') != row['environment_id'] or binding.get('generation') != row['generation']
                        or not isinstance(binding.get('release_id'), str) or not binding['release_id']
                        or not release_ok
                        or not isinstance(binding.get('secret'), str) or not 32 <= len(binding['secret']) <= 256):
                    raise ValueError('远程运行绑定没有通过原账号和代次核验')
                socket = node.sender_socket(row['environment_id'], str(ipaddress.ip_address(peer['sender_address'])))
                with self.store.lock:
                    if self.store.assignment(account['id']) != assignment:
                        raise ValueError('远程中继恢复期间原节点分配已变化')
                    self.transports.register(NodeTransport(assignment['node_id'], assignment['node_key'], account['id'],
                        row['environment_id'], assignment['revision'], row['generation'], socket, binding['secret'],
                        gateway_account_id=binding['account_id'], release_id=binding['release_id'],
                        binding_capabilities=extract_binding_capabilities(binding)))
                # 读取会自己进入归属锁并复核分配，避免中央重启后的第一次恢复重入数据库写锁。
                entry = self.transports.existing_cc(*scope)
                if entry is None:
                    return None
        if (not allow_previous_release
                and entry.release_id != configured_release(runtime)
                and not (allowed_prev_release is not None and entry.release_id == allowed_prev_release)):
            raise ValueError('远程运行绑定仍在原发行')
        return entry.project_binding(
            self._remote_transport_endpoint(runtime, entry.node_key, entry.environment_id, entry.assignment_revision)
        )

    def tui_transport_predecessors(self, account: dict, runtime, binding: dict, *,
                                   rollback_from: int | None = None, stopped: bool = False) -> list[dict]:
        """从可信更新或已完成迁移证明派生旧位置。

        :param account: 中央绑定账号。
        :param runtime: 中央环境管理器。
        :param binding: 已核验的现有发送器范围。
        :param rollback_from: 回切需要核对的最早登记代次。
        :param stopped: 是否已确认同一范围内的角色实际停止。
        :return: 不含秘密的旧绑定坐标。
        """
        current = self.store.assignment(account['id'])
        if current['phase'] != 'ready' or not current['enabled']:
            return []
        environment = binding['environment_id']
        generation = binding['generation']
        gateway_id = account['cc2api_account_id']
        if not stopped and binding.get('release_id') != configured_release(runtime):
            # 连续切流时已滚完的账号仍可能在上一批次，必须命中宿主的精确环境授权。
            if current['kind'] != 'ssh':
                return []
            entry = remote_node_environment_rollout(runtime, current['node_key'], environment)
            if (not entry or entry.get('kind') != 'claude' or entry.get('account_id') != account['id']
                    or entry.get('gateway_account_id') != gateway_id or entry.get('generation') != generation
                    or not entry.get('release_id') or entry['release_id'] != binding.get('release_id')):
                return []
        result = []

        def add(node, revision, previous, release, install=False):
            if (type(previous) is not int or not 0 < previous <= generation
                    or (previous == generation and not stopped) or not release):
                return
            if node == 'local':
                key = hashlib.sha256(runtime.deployment.encode()).hexdigest()[:12]
                endpoints = [f'http://flower2api-{key}-{environment}:8091',
                             f'http://v3-{key}-account-{environment}:8091']
            else:
                endpoints = [self._remote_transport_endpoint(runtime, node, environment, revision)]
            result.extend({'account_id': gateway_id, 'environment_id': environment,
                'generation': previous, 'release_id': release, 'endpoint': endpoint,
                **({'system_install': True} if install else {})} for endpoint in endpoints)

        if current['kind'] == 'local' and os.environ.get('V3_UPDATE_GATE_DIR'):
            try:
                rollout = read_rollout(Path(os.environ['V3_UPDATE_GATE_DIR']), runtime.deployment,
                    runtime.release_id, configured_release(runtime))
            except (OSError, ValueError):
                rollout = None
            rollout = rollout or {}
            install_sources = set()
            if not stopped and re.fullmatch(r'[a-f0-9]{32}', environment):
                checkpoint = runtime.data / 'environments' / environment / 'runtime/account-rollout.json'
                try:
                    completed = strict_json(safe_read(checkpoint, private=True))
                except (OSError, ValueError):
                    completed = None
                for source in local_install_sources(completed, environment, account['id'], gateway_id,
                        generation, binding['release_id']):
                    install_sources.add((source['generation'], source['release_id']))
                    add('local', current['revision'], source['generation'], source['release_id'], install=True)
            entry = rollout.get('environments', {}).get(environment)
            if entry is None:
                entry = rollout.get('rebuilt_environments', {}).get(environment)
            if entry is None:
                entry = rollout.get('stopped_environments', {}).get(environment, {})
            origin = entry.get('origin', {})
            if (entry.get('account_id') == account['id'] and entry.get('gateway_account_id') == gateway_id
                    and origin.get('environment_id') == environment and origin.get('protocol') == 1
                    and (entry.get('generation'), origin.get('release')) not in install_sources):
                add('local', current['revision'], entry.get('generation'), origin.get('release'))
        elif current['kind'] == 'ssh':
            for previous, release, install in self._tui_node_predecessors(account, runtime, current, binding, rollback_from):
                add(current['node_key'], current['revision'], previous, release, install=not stopped and install)

        connection = self.store.database()
        try:
            moved = connection.execute("SELECT * FROM node_migrations WHERE account_id=? AND phase='completed' "
                "ORDER BY updated_at DESC,operation_id DESC LIMIT 1", (account['id'],)).fetchone()
        finally:
            connection.close()
        if moved:
            record = json.loads(moved['record_json'])
            execution = record.get('checkpoints', {}).get('execution', {})
            source_generation = record.get('source_generation')
            target_generation = record.get('target_generation')
            migration_release = execution.get('account_release')
            # 目标节点已经换版时，只有同一位置的可信前驱能接上原迁移。
            if (record.get('environment_id') == environment and current['node_id'] == moved['target_node_id']
                    and record.get('target_revision') == current['revision']
                    and type(source_generation) is int and type(target_generation) is int
                    and 0 < source_generation < target_generation <= generation
                    and execution.get('gateway_account_id') == gateway_id
                    and execution.get('target_node_key') == current['node_key']
                    and (migration_release == binding['release_id'] or any(
                        proof['release_id'] == migration_release and proof['generation'] >= target_generation
                        for proof in result))):
                add(execution['source_node_key'], record['source_revision'], source_generation, migration_release)
        return result

    def remote_cc_state(self, account: dict, row: dict, runtime, assignment: dict, *,
                        allow_partial: bool = False) -> tuple[str, str] | None:
        """在所属节点锁内核实实际停机或运行绑定，仅返回状态及账号镜像批次。

        :param account: 原工程账号及网关绑定。
        :param row: 待核对的环境和代次。
        :param runtime: 中央部署身份。
        :param assignment: 冻结的节点及分配版本。
        :param allow_partial: 仅恢复作业再次停机前允许补查发送器已退出的同代环境。
        :return: 状态与发行批次，证据不符时返回 None。
        """
        gateway_id = account['cc2api_account_id']
        request = NodeTransportInspection(node_key=assignment['node_key'], account_id=account['id'],
            environment_id=row['environment_id'], assignment_revision=assignment['revision'], version='2.1.293',
            transport_gateway_account=gateway_id, verify_stopped=True)
        node = self.connection(assignment['node_id'])
        response = node.prepare_environment(node_container_name(runtime.deployment, assignment['node_key']),
            request.model_dump(exclude_none=True), inspect=True)
        if not isinstance(response, dict):
            return None
        if allow_partial and response == {'protocol': 1, 'node_key': request.node_key,
                'assignment_revision': request.assignment_revision, 'binding': None}:
            # 发送器或网络已退出时原传输检查只能返回空绑定。另取同节点锁内的观察，
            # 仅作为继续停机的依据，绝不能替代真正的 stopped 回执。
            inspection = NodeInspection(node_key=request.node_key, account_id=request.account_id,
                environment_id=request.environment_id, assignment_revision=request.assignment_revision, version=request.version)
            peer = node.prepare_environment(node_container_name(runtime.deployment, request.node_key),
                inspection.model_dump(exclude_none=True), inspect=True)
            if not isinstance(peer, dict):
                return None
            expected = {'protocol': 1, 'node_key': request.node_key, 'assignment_revision': request.assignment_revision,
                'account_id': request.account_id, 'gateway_account_id': gateway_id,
                'environment_id': request.environment_id, 'generation': row['generation'], 'busy': False}
            roles, release = peer.get('role_status'), peer.get('runtime_release')
            if (any(type(peer.get(k)) is not type(v) or peer[k] != v for k, v in expected.items())
                    or peer.get('state') not in ('ready', 'cli_reconcile') or not isinstance(roles, dict)
                    or any(roles.get(k) not in ('running', 'exited', 'dead', 'created') for k in ('cli', 'sender', 'network'))
                    or roles['sender'] == roles['network'] == 'running' or not isinstance(release, str) or not release):
                return None
            return 'partial', release
        binding, stopped = response.get('binding'), response.get('stopped')
        if (binding is None) == (stopped is None):
            return None
        proof = stopped if binding is None else binding
        if (response.get('protocol') != 1 or response.get('node_key') != assignment['node_key']
                or response.get('assignment_revision') != assignment['revision']
                or not isinstance(proof, dict) or type(proof.get('account_id')) is not int or type(proof.get('generation')) is not int
                or (proof.get('account_id'), proof.get('environment_id'), proof['generation'])
                != (gateway_id, row['environment_id'], row['generation'])):
            return None
        release = proof.get('release_id')
        if not isinstance(release, str) or not release:
            return None
        if binding is None:
            return 'stopped', release
        if not isinstance(binding.get('secret'), str) or not 32 <= len(binding['secret']) <= 256:
            return None
        return 'running', release

    def remote_stopped_release(self, account: dict, row: dict, runtime, assignment: dict) -> str | None:
        """只接受已核实的停机回执。@param account 原账号。@param row 原环境。@param runtime 中央运行时。
        @param assignment 原节点分配。@return 已停止的账号镜像批次，运行或证据不符时返回 None。
        """
        state = self.remote_cc_state(account, row, runtime, assignment)
        return state[1] if state and state[0] == 'stopped' else None

    def _tui_stopped_scope(self, account: dict, runtime, assignment: dict) -> dict | None:
        def stopped_row():
            connection = self.store.database()
            try:
                return connection.execute("""
                    SELECT e.* FROM account_environments e JOIN accounts a ON a.id=e.account_id
                    WHERE a.id=? AND a.cc2api_account_id=? AND a.deleted_at IS NULL AND e.state='stopped'
                    """, (account['id'], account['cc2api_account_id'])).fetchone()
            finally:
                connection.close()

        row = stopped_row()
        if row is None:
            return None
        row = dict(row)
        environment = row['environment_id']
        gateway_id = account['cc2api_account_id']
        if assignment['kind'] == 'ssh':
            release = self.remote_stopped_release(account, row, runtime, assignment)
            endpoint = self._remote_transport_endpoint(runtime, assignment['node_key'], environment, assignment['revision'])
        else:
            with runtime.environment_lock(environment):
                latest = stopped_row()
                if (latest is None or latest['environment_id'] != environment
                        or latest['generation'] != row['generation'] or runtime.environment_jobs(environment)):
                    return None
                latest = dict(latest)
                runtime._check_node_fence(latest)
                _stopped(runtime, latest)
                release = role_release(runtime, latest)
                endpoint = f'http://{account_container_prefix(runtime.deployment)}{environment}:8091'
        if not isinstance(release, str) or not release:
            return None
        return {'account_id': gateway_id, 'environment_id': environment, 'generation': row['generation'],
            'release_id': release, 'endpoint': endpoint}

    def _tui_node_predecessors(self, account: dict, runtime, assignment: dict, binding: dict,
                               first: int | None) -> list[tuple[int, str, bool]]:
        environment = binding['environment_id']
        generation = binding['generation']
        try:
            node = self.store.get(assignment['node_id'])
            digest = hashlib.sha256(node['config_json'].encode()).hexdigest()
            directory = self.connection(assignment['node_id']).private / 'maintenance'
            journal = strict_json(safe_read(directory / 'current.json', _NODE_MAINTENANCE_LIMIT, private=True),
                _NODE_MAINTENANCE_LIMIT)
        except (OSError, ValueError):
            return []

        def source_binding(job):
            fence = _tui_upgrade_source(job, account, assignment, environment, digest)
            previous = fence.get('generation') if fence else None
            origin = job.get('carried_origins', {}).get(environment)
            release = origin['release'] if origin else job.get('old_account_release')
            if origin and (origin['generation'] != previous or origin['revision'] != assignment['revision']
                    or origin['account_id'] != account['id'] or origin['gateway_account_id'] != account['cc2api_account_id']):
                return None
            if type(previous) is not int or not 0 < previous <= generation or not isinstance(release, str) or not release:
                return None
            scope = (job.get('tui_install_environments') or {}).get(environment)
            installed = (job.get('tui_install_targets') or {}).get(str(account['id']))
            target_generation = installed.get('generation') if isinstance(installed, dict) else None
            install = (job.get('tui_install') and scope and scope['account_id'] == account['id']
                and scope['gateway_account_id'] == account['cc2api_account_id'] and scope['generation'] == previous
                and type(target_generation) is int and previous <= target_generation <= generation
                and (target_generation > previous or release == job.get('target_account_release'))
                and (installed.get('account_id'), installed.get('environment_id'), installed.get('release_id'))
                == (account['cc2api_account_id'], environment, job.get('target_account_release')))
            return previous, release, target_generation if install else None

        # 仅换控制组件时，健康账号没有新隔离回执。沿真实交接链读取最后一次账号换版凭据。
        proof_job = journal
        visited = set()
        while proof_job.get('carry_only') and environment not in proof_job.get('carried_origins', {}):
            prior = proof_job.get('previous_rolling')
            if not prior or not re.fullmatch('[a-f0-9]{32}', prior) or prior in visited:
                return []
            visited.add(prior)
            try:
                parent = strict_json(safe_read(directory / (prior + '.json'), _NODE_MAINTENANCE_LIMIT, private=True),
                    _NODE_MAINTENANCE_LIMIT)
            except (OSError, ValueError):
                return []
            if (parent.get('job_id') != prior or parent.get('superseded_by') != proof_job.get('job_id')
                    or parent.get('phase') != 'rolling' or not parent.get('rolling_mode')
                    or parent.get('target_release') != proof_job.get('old_release')
                    or parent.get('target_account_release') != journal.get('target_account_release')
                    or parent.get('config_sha256') != digest or parent.get('node_key') != assignment['node_key']
                    or parent.get('leases') or f"claude:{account['id']}" in parent.get('account_failures', {})):
                return []
            proof_job = parent
        if visited and str(account['id']) not in proof_job.get('restored_accounts', ()):
            return []
        previous = source_binding(proof_job)
        if previous is None:
            return []
        phase = journal.get('phase')
        if phase == 'completed' and _matches_upgrade_account_release(journal, node, configured_release(runtime)):
            install = previous[2] == generation
            result = [(previous[0], previous[1], install)]
        elif (phase in ('restoring', 'rolling') and not journal.get('platform_operation')
                and journal.get('target_account_release') == binding.get('release_id')
                and (phase != 'rolling' or str(account['id']) in (proof_job.get('restored_accounts') or ()))
                and self.node_account_admitted(
                    node,
                    kind='claude',
                    account_id=account['id'],
                    environment_id=environment,
                    target_release=runtime.release_id,
                    account_release=configured_release(runtime),
                    check_tui_install=bool(journal.get('tui_install')),
                )):
            # 节点部分恢复或逐号滚动期间，对已恢复且租约已归还并获准接单的账号开放同作业前驱证明，
            # 使新轮与旧工具回填可无缝衔接，避免同节点其他号等待时因缺失前驱返回 503。
            install = previous[2] == generation
            result = [(previous[0], previous[1], install)]
        elif first is not None and phase == 'rolled_back' and previous[1] == binding['release_id']:
            # 恢复原发行只确定回查起点，发行之间的前驱仍来自已完成换版。
            result = []
            install = False
        else:
            return []
        # 账号可能跨过多次换版才发起新轮。普通绑定和回退都沿用已完成的连续升级证据。
        if first is not None and previous[0] < first:
            return result

        candidates = []
        for path in directory.glob('*.json'):
            if not re.fullmatch(r'[a-f0-9]{32}\.json', path.name) or path.stem in visited:
                continue
            try:
                archive = strict_json(safe_read(path, _NODE_MAINTENANCE_LIMIT, private=True), _NODE_MAINTENANCE_LIMIT)
                # 整批被接管时，只有实际恢复且已归还租约的账号可延续前驱链。
                key = str(account['id'])
                if archive.get('phase') != 'completed' and not (
                        archive.get('phase') == 'rolling' and archive.get('rolling_mode') is True
                        and archive.get('superseded_by') and key in archive.get('restored_accounts', ())
                        and key not in archive.get('leases', {}) and f'claude:{key}' not in archive.get('account_failures', {})):
                    continue
                predecessor = source_binding(archive)
                target = archive.get('target_account_release')
                if (predecessor and (first is None or predecessor[0] >= first)
                        and isinstance(target, str) and target and archive.get('job_id') == path.stem):
                    candidates.append((predecessor[0], path.stat().st_mtime_ns, target, predecessor))
            except (OSError, ValueError):
                # 损坏的归档不能承接换版。其余有效证据仍可供同账号核对。
                continue
        for source_generation, _, target, predecessor in sorted(candidates, key=lambda item: item[:2], reverse=True):
            if source_generation <= previous[0] and target == previous[1]:
                # 系统安装回执仅沿实测目标代次连续承接，常规绑定仍可按原规则回查。
                install = install and predecessor[2] == previous[0]
                result.append((predecessor[0], predecessor[1], install))
                previous = predecessor
        return result

    def tui_rollback_status(self, account: dict, runtime, binding: dict | None, first: int) -> dict | None:
        """核验离开 V2 所需的同账号位置和换版来源。

        :param account: 中央唯一绑定的账号行。
        :param runtime: 中央运行环境。
        :param binding: 原路径读取的已运行发送器。
        :param first: 网关登记的旧代次。历史无代次格式传零。
        :return: 当前运行或已停止范围及同位置换版证据。
        """
        assignment = self.store.assignment(account['id'])
        if assignment['phase'] != 'ready' or not assignment['enabled']:
            return None
        if binding is None:
            scope = self._tui_stopped_scope(account, runtime, assignment)
        else:
            scope = {key: binding[key] for key in ('account_id', 'environment_id', 'generation', 'release_id', 'endpoint')}
        if scope is None or scope['generation'] < first:
            return None
        predecessors = self.tui_transport_predecessors(
            account, runtime, scope, rollback_from=first, stopped=binding is None)
        if assignment['kind'] == 'ssh':
            endpoint = self._remote_transport_endpoint(runtime, assignment['node_key'], scope['environment_id'], assignment['revision'])
            if scope['endpoint'] != endpoint:
                return None
        elif binding is None:
            # 旧单仓和当前名字指向同一部署环境，已停证明覆盖两个原有绑定名字。
            key = hashlib.sha256(runtime.deployment.encode()).hexdigest()[:12]
            predecessors.append({**scope, 'endpoint': f"http://v3-{key}-account-{scope['environment_id']}:8091"})
        if self.store.assignment(account['id']) != assignment:
            return None
        return {'scope': scope, 'predecessors': predecessors, 'stopped': binding is None}

    def prepare_remote_cli(self, account: dict, runtime, gateway, quota_identity: str) -> dict:
        """按原绑定准备远程CLI环境，独立账号保留原本地刷新所有权。

        :param account: 当前账号。
        :param runtime: 中央环境登记。
        :param gateway: 原唯一网关。
        :param quota_identity: 原额度身份。
        :return: 原发送器绑定或独立账号的实际环境回执。
        """
        return self._prepare_remote(account, runtime, gateway, quota_identity,
            cli_only=account.get('cc2api_account_id') is None)

    def prepare_remote_login(self, account: dict, runtime, gateway, quota_identity: str, sid: str) -> dict:
        """为已有账号明确重授权准备CLI布局，不启动auth login。

        :param account: 原已有正ID账号；绑定或独立归属保持。
        :param runtime: 中央环境登记。
        :param gateway: 原唯一网关。
        :param quota_identity: 原稳定账号身份。
        :param sid: 本次明确登录SID。
        :return: 原Node实际环境和分配回执，保持无发送器绑定。
        """
        remote_id=account.get('cc2api_account_id')
        if (type(account.get('id')) is not int or account['id']<1
                or remote_id is not None and (type(remote_id) is not int or remote_id<1)
                or not isinstance(sid,str) or re.fullmatch('[a-f0-9]{12}',sid) is None):
            raise ValueError('已有账号登录准备需要原正账号ID、原绑定及明确SID')
        return self._prepare_remote(account,runtime,gateway,quota_identity,cli_only=True,login_sid=sid)

    def _remote_rollout_entry(self, node_row: dict, *, kind: str, account_id: int,
                              environment_id: str | None) -> dict | None:
        """读取宿主签发的跨版本远端节点放行记录并核验账号与环境归属。
        @param node_row 中央节点记录。@param kind claude 或 agy。
        @param account_id 编排账号 ID（claude）或网关账号 ID（agy）。@param environment_id 可选环境 ID。
        @return 匹配的环境放行项或 None。
        """
        node_key = node_row.get('node_key')
        if not node_key:
            return None
        runtime = getattr(getattr(self, 'synchronization', None), 'runtime', None)
        node_entry = remote_node_rollout(runtime, node_key)
        if not node_entry:
            return None
        envs = node_entry.get('environments') or {}
        if environment_id is not None:
            env = envs.get(environment_id)
            if not isinstance(env, dict) or env.get('kind') != kind:
                return None
            if kind == 'agy' and env.get('gateway_account_id') != account_id:
                return None
            if kind == 'claude' and env.get('account_id') != account_id:
                return None
            return env
        for env in envs.values():
            if not isinstance(env, dict) or env.get('kind') != kind:
                continue
            if kind == 'agy' and env.get('gateway_account_id') == account_id:
                return env
            if kind == 'claude' and env.get('account_id') == account_id:
                return env
        return None

    def node_account_admitted(self, node_row: dict, *, kind: str, account_id: int, environment_id: str | None,
                              target_release: str | None, account_release: str | None = None,
                              check_tui_install: bool = False) -> bool:
        """核验远程节点上单个账号是否具备当前目标发行的接单资格（支持跨版本预热/滚动放行与部分恢复独立放行）。

        全节点已处于 ``prepared`` 且发行一致时直接放行；否则在全局门禁空闲时，
        依次核对：1) 停机前只读预热阶段；2) 宿主签发的 ``remote_nodes`` 跨版本预热/滚动放行范围
        （仅放行未持有本轮滚动租约且未失败的健康账号）；3) 部分恢复独立放行日志。

        :param node_row: 中央 ``cluster_nodes`` 内部记录。
        :param kind: ``claude`` 或 ``agy``。
        :param account_id: 编排账号 ID（Claude）或网关账号 ID（AGY）。
        :param environment_id: 可选环境 ID，用于核对作业归属与安装目标。
        :param target_release: 预期节点控制组件发行标识。
        :param account_release: 可选预期账号镜像发行标识。
        :param check_tui_install: 是否同时核对 ``tui_install_targets`` 目标绑定。
        :return: 该账号允许接单返回 True，否则返回 False。
        """
        if not target_release:
            return False
        preparation = json.loads(node_row['preparation_json']) if node_row.get('preparation_json') else {}
        if preparation.get('state') == 'prepared' and preparation.get('release') == target_release:
            return True
        if UPDATE_GATE.state().get('phase') != 'idle':
            return False
        # 停机前预检与预下载阶段（含预下载失败）未触碰任何运行容器：
        # 若原已验证运行组件匹配目标发行且不存在未收口维护日志，允许原服务持续接单实现零停服。
        if preparation.get('phase') in ('checking', 'prefetching', 'prefetching_cli'):
            original = preparation.get('original_preparation') or {}
            if (original.get('state') == 'prepared'
                    and original.get('release') == target_release
                    and (account_release is None or original.get('account_release') in (None, account_release))
                    and not self._has_unfinished_maintenance(node_row['node_key'])):
                return True
        # 跨版本预热与逐号滚动窗口：宿主在 central gate 签发的 remote_nodes 授权旧版健康远端账号继续接单。
        # 包含单号等待（waiting）与单号部分失败（restoring_partial），仅按目标账号自身的租约/失败状态裁决。
        if (preparation.get('state') == 'prepared'
                or preparation.get('phase') in (None, 'ready', 'checking', 'prefetching', 'prefetching_cli',
                                                'switching_control', 'rolling', 'waiting', 'restoring_partial')):
            remote_env = self._remote_rollout_entry(
                node_row, kind=kind, account_id=account_id, environment_id=environment_id
            )
            if remote_env is not None:
                journal = self.private_root / node_row['node_key'] / 'maintenance/current.json'
                rolling_job = None
                try:
                    if not journal.is_symlink() and journal.is_file():
                        rolling_job = json.loads(journal.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    rolling_job = None
                if (isinstance(rolling_job, dict)
                        and rolling_job.get('phase') not in ('completed', 'rolled_back', 'platform_restored')):
                    # 若当前进入的是传统全停机（非 rolling_mode）且已离开只读阶段，交由下方 restoring 逻辑裁决。
                    if not rolling_job.get('rolling_mode') and rolling_job.get('phase') not in ('draining', 'checking', 'prefetching'):
                        rolling_blocked = True
                    else:
                        account_key = str(account_id)
                        active_leases = rolling_job.get('agy_leases' if kind == 'agy' else 'leases') or {}
                        failures = rolling_job.get('account_failures') or {}
                        failure = failures.get(f'{kind}:{account_key}')
                        rolling_blocked = (
                            account_key in active_leases
                            or (isinstance(failure, dict) and failure.get('code') != 'waiting')
                        )
                else:
                    rolling_blocked = False
                if not rolling_blocked:
                    return True
        # 若远端同步已进入 rolling_mode（即使节点已升至 target_release 或处于 waiting/restoring_partial），
        # 仍按账号粒度核对租约与失败，避免单号等待或失败拖垮同节点健康兄弟账号。
        if (preparation.get('phase') in ('rolling', 'waiting', 'restoring_partial')
                and preparation.get('current_release') == target_release):
            journal = self.private_root / node_row['node_key'] / 'maintenance/current.json'
            try:
                if not journal.is_symlink() and journal.is_file():
                    rolling_job = json.loads(journal.read_text(encoding='utf-8'))
                else:
                    rolling_job = None
            except (OSError, ValueError):
                rolling_job = None
            if (isinstance(rolling_job, dict)
                    and rolling_job.get('node_key') == node_row['node_key']
                    and rolling_job.get('target_release') == target_release
                    and rolling_job.get('rolling_mode') is True
                    and rolling_job.get('phase') == 'rolling'
                    and not rolling_job.get('platform_operation')):
                account_key = str(account_id)
                active_leases = rolling_job.get('agy_leases' if kind == 'agy' else 'leases') or {}
                failure = (rolling_job.get('account_failures') or {}).get(f'{kind}:{account_key}')
                if account_key not in active_leases and not (isinstance(failure, dict) and failure.get('code') != 'waiting'):
                    return True
        if (preparation.get('phase') not in ('restoring', 'restoring_partial')
                and preparation.get('current_release') != target_release):
            return False
        journal = self.private_root / node_row['node_key'] / 'maintenance/current.json'
        try:
            if journal.is_symlink() or not journal.is_file():
                return False
            job = json.loads(journal.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        if (not isinstance(job, dict) or job.get('node_key') != node_row['node_key']
                or job.get('target_release') != target_release or job.get('phase') != 'restoring'
                or job.get('platform_operation')):
            return False
        account_key = str(account_id)
        failures = job.get('account_failures') or {}
        if kind == 'agy':
            if (account_key not in (job.get('agy_restored') or ())
                    or account_key in (job.get('agy_leases') or {})
                    or f'agy:{account_key}' in failures):
                return False
            matched = any(
                item.get('account_id') == account_id
                and (environment_id is None or (item.get('environment') or {}).get('environment_id') == environment_id)
                for item in (job.get('agy_accounts') or ())
            )
            return matched
        if kind != 'claude':
            return False
        if (account_key not in (job.get('restored_accounts') or ())
                or account_key in (job.get('leases') or {})
                or f'claude:{account_key}' in failures):
            return False
        matched_item = next(
            (item for item in (job.get('accounts') or ())
             if (item.get('account') or {}).get('id') == account_id
             and (environment_id is None or (item.get('environment') or {}).get('environment_id') == environment_id)),
            None,
        )
        if matched_item is None:
            return False
        env_id = environment_id or (matched_item.get('environment') or {}).get('environment_id')
        if check_tui_install and env_id and env_id in (job.get('tui_install_environments') or {}):
            target = (job.get('tui_install_targets') or {}).get(account_key)
            if (not isinstance(target, dict) or target.get('environment_id') != env_id
                    or (account_release is not None and target.get('release_id') != account_release)):
                return False
        return True

    def _prepare_remote(self, account: dict, runtime, gateway, quota_identity: str, *, cli_only: bool,
                        login_sid: str | None = None, prepare_tui: bool = False) -> dict:
        name = account.get('name')
        if (not isinstance(name, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,128}', name)
                or account.get('profile_path') != 'profiles/' + name):
            raise ValueError('远程账号 profile 归属无效')
        row = runtime._row(name, account['id'], account.get('timezone'))
        with runtime.environment_lock(row['environment_id']):
            row = runtime._row(name, account['id'], account.get('timezone'))
            if 'account_deletion' in json.loads(row['fingerprint_json']):
                raise RuntimeBusy('原工程账号正在删除')
            assignment = self.store.assignment(account['id'])
            if assignment['kind'] != 'ssh' or not assignment['enabled'] or assignment['phase'] != 'ready':
                raise RuntimeBusy('远程节点尚未接单或正在维护')
            node_row = self.store.get(assignment['node_id'])
            if not self.node_account_admitted(
                    node_row,
                    kind='claude',
                    account_id=account['id'],
                    environment_id=row['environment_id'],
                    target_release=runtime.release_id,
            ):
                if self.synchronization is not None:
                    self.prepare_node(node_row['id'], node_row['revision'], automatic=True)
                raise RuntimeBusy('所属节点正在后台准备运行组件，请稍后重试')
            remote_env = remote_node_environment_rollout(runtime, node_row['node_key'], row['environment_id'])
            allowed_prev_release = (
                remote_env.get('release_id')
                if isinstance(remote_env, dict)
                and remote_env.get('kind') == 'claude'
                and remote_env.get('account_id') == account['id']
                and remote_env.get('gateway_account_id') == account['cc2api_account_id']
                and remote_env.get('generation') == row['generation']
                else None
            )
            preparation = json.loads(node_row['preparation_json']) if node_row.get('preparation_json') else {}
            # node-control 热换窗（switching_control）或跨版本预热放行期间，仅对运行态环境复用已核验绑定，
            # 避免触发 prepare 且不将请求路由至已停机发送器；CC V2 新轮（prepare_tui=True）同样复用
            # 经宿主 remote_nodes 授权的存活发送器，由网关随后的 /internal/status 核验直发能力。
            if (not cli_only
                    and row.get('state') in ('ready', 'cli_reconcile')
                    and (preparation.get('phase') == 'switching_control' or allowed_prev_release is not None)):
                existing = self.transports.existing_cc(
                    node_row['node_key'], row['environment_id'], assignment['revision'],
                    row['generation'], account['cc2api_account_id'],
                )
                target_account_release = configured_release(runtime)
                if existing is not None and (
                    existing.release_id == target_account_release
                    or (allowed_prev_release is not None and existing.release_id == allowed_prev_release)
                ):
                    return existing.project_binding(self._remote_transport_endpoint(
                        runtime, existing.node_key, existing.environment_id, existing.assignment_revision
                    ))
            # 冷请求恰逢 node-control 热换窗时执行有界短等（≤5s），待新控制容器就绪再调用 prepare。
            if preparation.get('phase') == 'switching_control':
                wait_until = time.monotonic() + 5.0
                while time.monotonic() < wait_until:
                    time.sleep(0.25)
                    node_row = self.store.get(assignment['node_id'])
                    preparation = json.loads(node_row['preparation_json']) if node_row.get('preparation_json') else {}
                    if preparation.get('phase') != 'switching_control':
                        break
            request = self.build_preparation(account, row, node_row['node_key'], assignment['revision'], runtime, gateway, quota_identity,
                cli_only=cli_only,login_sid=login_sid)
            if prepare_tui:
                request = request.model_copy(update={'gateway_config': {**request.gateway_config, '_prepare_tui': True}})
            node = self.connection(node_row['id'])
            node.docker_socket()
            peer = self.deliver_preparation(node_row['id'], node_container_name(runtime.deployment, node_row['node_key']), request)
            return self._adopt_remote(
                account, row, assignment, node_row, peer, runtime, gateway,
                cli_only=cli_only, allowed_previous_release=allowed_prev_release,
            )

    def _adopt_remote(self, account: dict, row: dict, assignment: dict, node_row: dict, peer: dict,
                      runtime, gateway, *, cli_only: bool, maintenance: bool = False,
                      expected_release: str | None = None, allowed_previous_release: str | None = None) -> dict:
        """核对实际回执并按同一归属镜像环境及传输，维护恢复保留管理员暂停偏好。"""
        node = self.connection(node_row['id'])
        actual, binding = peer.get('environment'), peer.get('binding')
        if (not isinstance(actual, dict)
                or peer.get('assignment_revision') != assignment['revision']
                or actual.get('environment_id') != row['environment_id'] or actual.get('account_id') != account['id']
                or actual.get('name') != account['name'] or actual.get('state') not in ('ready', 'cli_reconcile')
                or type(actual.get('generation')) is not int or actual['generation'] < row['generation']
                or actual.get('isolation_version') != 2):
            raise ValueError('远程环境回执与中央身份不一致')
        expected_rel = expected_release or configured_release(runtime)
        release_ok = (
            isinstance(binding, dict)
            and (binding.get('release_id') == expected_rel
                 or (allowed_previous_release is not None and binding.get('release_id') == allowed_previous_release))
        )
        if not cli_only and (not isinstance(binding, dict) or binding.get('environment_id') != row['environment_id']
                or binding.get('account_id') != account['cc2api_account_id']
                or binding.get('generation') != actual['generation']
                or not release_ok
                or not isinstance(binding.get('secret'), str) or not 32 <= len(binding['secret']) <= 256):
            raise ValueError('远程环境或发送器回执与中央身份不一致')
        if cli_only and binding is not None:
            raise ValueError('独立CLI准备返回了额外传输绑定')
        address = str(ipaddress.ip_address(peer.get('sender_address', '')))
        before, after = json.loads(row['fingerprint_json']), json.loads(actual['fingerprint_json'])
        if any(before.get(key) != after.get(key) for key in ('hostname', 'machine_id', 'mac', 'tz', 'lang')):
            raise ValueError('远程环境的持久身份发生不匹配')
        fields = ('fingerprint_json', 'generation', 'container_id', 'state', 'network_container_id',
            'sender_container_id', 'isolation_version')
        with self.store.lock:
            connection = self.store.database()
            try:
                with connection:
                    current = connection.execute('SELECT b.node_id,b.revision,b.phase FROM account_node_assignments b '
                        'JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=? AND (n.enabled=1 OR ?=1) AND n.deleted_at IS NULL',
                        (account['id'], int(maintenance))).fetchone()
                    if current is None or tuple(current) != (assignment['node_id'], assignment['revision'], 'ready'):
                        raise ValueError('环境准备期间账号节点归属已变化')
                    result = connection.execute('UPDATE account_environments SET '
                        + ','.join(key + '=?' for key in fields)
                        + ' WHERE environment_id=? AND account_id=? AND generation<=?',
                        (*(actual[key] for key in fields), row['environment_id'], account['id'], actual['generation']))
                    if result.rowcount != 1:
                        raise ValueError('中央环境代次已变化，请重新读取')
            finally:
                connection.close()
        if cli_only:
            return {'environment': actual, 'assignment_revision': assignment['revision'], 'node_key': node_row['node_key']}
        path = node.sender_socket(row['environment_id'], address)
        self.transports.register(NodeTransport(node_row['id'], node_row['node_key'], account['id'], row['environment_id'],
            assignment['revision'], actual['generation'], path, binding['secret'],
            gateway_account_id=binding['account_id'], release_id=binding['release_id'],
            binding_capabilities=extract_binding_capabilities(binding)))
        endpoint = self._remote_transport_endpoint(runtime, node_row['node_key'], row['environment_id'], assignment['revision'])
        for notification in peer.get('native_notifications', []):
            if notification == account['cc2api_account_id']:
                try:
                    gateway._request('POST', f'/admin/accounts/{notification}/native-preparation', {})
                except Exception:
                    # 与原运行时相同，通知失败保留业务惰性准备路径，后续请求可补偿。
                    pass
        return {**binding, 'endpoint': endpoint}

    def remote_summary(self, row: dict, runtime, version: str, observation: dict | None = None) -> dict:
        """核对所属节点返回的真实只读环境摘要。

        :param row: 中央持久环境身份及代次。
        :param runtime: 中央发布身份。
        :param version: 当前CLI版本。
        :param observation: 原Gateway同账号的准备观察，Node原读取器验证其实际代次和时效。
        :return: 明确标记来源及检查失败的公开运行摘要。
        """
        assignment = self.store.assignment(row['account_id'])
        unavailable = {'state': 'node_unreachable', 'busy': True,
            'role_status': {role: 'unknown' for role in ('cli', 'sender', 'network')},
            'can_reprofile': False, 'reprofile_message': '远程环境画像维护须在所属节点核对',
            'node_observed': False, 'node_message': '节点状态待核对，请检查节点连接与运行归属',
            'identity_status': '节点 CLI 身份待核对', 'physical_features': None,
            'native_kernel': None, 'native_kernels': {}, 'cli_versions': [],
            'content_capture': None, 'criu': None, 'runtime_release': None,
            'runtime_release_error': '所属节点的实际镜像来源待核对', 'platform_release': runtime.release_id}
        try:
            request = NodeInspection(node_key=assignment['node_key'], account_id=row['account_id'],
                environment_id=row['environment_id'], assignment_revision=assignment['revision'], version=version, observation=observation)
            node = self.connection(assignment['node_id'])
            value = node.prepare_environment(node_container_name(runtime.deployment, assignment['node_key']),
                request.model_dump(), inspect=True)
            if (value.get('account_id') != row['account_id'] or value.get('environment_id') != row['environment_id']
                    or value.get('assignment_revision') != assignment['revision']
                    or value.get('generation') != row['generation'] or type(value.get('busy')) is not bool):
                raise ValueError('节点摘要环境身份或代次已变化')
            connection = self.store.database()
            try:
                account = connection.execute('SELECT cc2api_account_id FROM accounts WHERE id=?', (row['account_id'],)).fetchone()
            finally:
                connection.close()
            if account is None or value.get('gateway_account_id') != account['cc2api_account_id']:
                raise ValueError('节点摘要的实际绑定已变化')
            # 滚动升级时旧节点仍会报告双版；中央只消费明确属于 293 的观察。
            kernels = value.get('native_kernels', {})
            if not isinstance(kernels, dict):
                raise ValueError('节点内核摘要格式无效')
            kernel = kernels.get('2.1.293', value.get('native_kernel'))
            if not isinstance(kernel, dict) or kernel.get('source_version') != '2.1.293':
                kernel = None
            fields = ('state', 'busy', 'role_status', 'identity_status', 'physical_features',
                'cli_versions', 'runtime_release', 'content_capture', 'criu')
            return {**unavailable, **{key: value[key] for key in fields}, 'node_observed': True,
                'native_kernel': kernel, 'native_kernels': {'2.1.293': kernel},
                'node_message': '已读取所属节点的实际环境', 'runtime_release_error': None}
        except (ValueError, OSError, DockerException, KeyError, TypeError):
            return unavailable

    def review_admission(self, row: dict, runtime, version: str, identity: str, *, include_refresh: bool = False) -> dict:
        """按原归属读取所属节点的实际私有评审准入状态。

        :param row: 原中央环境身份及代次。
        :param runtime: 原中央发布身份。
        :param version: 当前CLI检查版本。
        :param identity: 当前原账号额度身份。
        :param include_refresh: 同时读取同身份的原所有者待办。
        :return: 实际allowed/blocked/message，失联保持等待。
        """
        try:
            assignment=self.store.assignment(row['account_id'])
            if assignment['kind']!='ssh' or not assignment['enabled'] or assignment['phase']!='ready':
                raise RuntimeBusy('原节点尚未接单或正在维护')
            request=NodeReviewAdmission(node_key=assignment['node_key'],account_id=row['account_id'],
                environment_id=row['environment_id'],assignment_revision=assignment['revision'],version=version,
                quota_identity=identity,include_refresh=include_refresh)
            value=self.connection(assignment['node_id']).execution_environment(
                node_container_name(runtime.deployment,assignment['node_key']),request.model_dump(),'review-admission')
            expected={'protocol':1,'node_key':assignment['node_key'],'account_id':row['account_id'],
                'environment_id':row['environment_id'],'assignment_revision':assignment['revision'],'generation':row['generation']}
            if (set(value)!=set(expected)|({'admission','owner_refresh'} if include_refresh else {'admission'})
                    or any(value.get(key)!=item for key,item in expected.items())):
                raise ValueError('原节点评审准入身份或代次已变化')
            state=value['admission']
            if (not isinstance(state,dict) or set(state)-{'allowed','blocked','message'} or type(state.get('allowed')) is not bool
                    or type(state.get('blocked',False)) is not bool or not isinstance(state.get('message',''),str)
                    or len(state.get('message',''))>300):
                raise ValueError('原节点评审准入回执无效')
            result={'allowed':state['allowed'],'blocked':state.get('blocked',False),'message':state.get('message','')}
            if include_refresh:
                pending=value['owner_refresh']
                if pending is not None and (not isinstance(pending,dict)
                        or set(pending)!={'account_id','environment_id','environment_generation','identity','request_id',
                            'run_id','source','status','attempts','not_before'}
                        or pending.get('account_id')!=row['account_id'] or pending.get('environment_id')!=row['environment_id']
                        or pending.get('environment_generation')!=row['generation'] or pending.get('identity')!=identity
                        or re.fullmatch('[a-f0-9]{64}',str(pending.get('request_id',''))) is None
                        or re.fullmatch('[a-f0-9]{12}',str(pending.get('run_id',''))) is None
                        or re.fullmatch(r'run:'+pending.get('run_id','')+r':[0-9]+',str(pending.get('source',''))) is None
                        or pending.get('status') not in ('waiting','refreshing','error')
                        or type(pending.get('attempts')) is not int or not 0<=pending['attempts']<=2
                        or type(pending.get('not_before')) not in (int,float)):
                    raise ValueError('原Node所有者刷新待办身份或内容需要核对')
                result['owner_refresh']=pending
            return result
        except (ValueError,OSError,DockerException,KeyError,TypeError,RuntimeBusy):
            return {'allowed':False,'blocked':False,'message':'节点私有评审状态待核对，请检查连接与环境归属'}

    def assign_initial(self, account: dict, runtime, node_id: int, revision: int) -> dict:
        """人工指定首次执行节点，保留已有环境的迁移边界。

        :param account: 已在中央身份锁内读取的账号。
        :param runtime: 原环境登记器。
        :param node_id: 管理员选择的目标。
        :param revision: 原分配版本。
        :return: 最新持久归属。
        """
        with runtime._account_lock(account):
            current = self.store.assignment(account['id'])
            if current['revision'] != revision or current['phase'] != 'ready':
                raise ValueError('账号节点归属已变化，请刷新后重试')
            if current['node_id'] == node_id:
                return current
            row = runtime._row(account['name'], account['id'], account.get('timezone'))
            root = runtime.data / 'environments' / row['environment_id']
            if root.exists() or root.is_symlink() or current['kind'] != 'local':
                raise ValueError('账号已有节点资料，请使用迁移操作保留资料与身份')
            if runtime.environment_jobs(row['environment_id']):
                raise ValueError('账号有活动工作，请等待工作完成后重试')
            return self.store.assign_unstarted(account['id'], node_id, revision)

    def check(self, node_id: int, revision: int) -> dict:
        """更新原配置版本的连接和资源观测。

        :param node_id: 节点 ID。
        :param revision: 页面看到的版本。
        :return: 当前节点公开投影；连接失败保留明确失败状态。
        """
        row = self.store.get(node_id)
        if row['revision'] != revision:
            raise ValueError('节点配置已变化，请刷新后重试')
        if json.loads(row['preparation_json'] or '{}').get('removal'):
            raise ValueError('节点已进入移除流程，请继续原操作')
        try:
            observation = self._local_observation() if row['kind'] == 'local' else self.connection(node_id).observe()
        except NodeSshError as error:
            observation = {'state': 'unreachable', 'observed_at': time.time(), 'stale': False,
                'reason': str(error), 'reason_code': error.reason}
        except (ValueError, OSError, DockerException):
            observation = {'state': 'unreachable', 'observed_at': time.time(), 'stale': False,
                'reason': '节点检查失败，请核对 SSH 身份、网络、Linux 平台及 Docker 权限'}
        if not self.store.save_observation(node_id, revision, observation):
            raise ValueError('检查期间节点配置已变化，请刷新后重试')
        return next(item for item in self.store.list() if item['id'] == node_id)

    def prepare_node(self, node_id: int, revision: int, *, automatic: bool = False, installer_override=None,
                     maintenance: dict | None = None, stage_only: bool = False) -> dict:
        """登记后台安装并立即返回，原作业持续参与平台排空。

        :param node_id: 节点。
        :param revision: 原版本。
        :return: 当前公开节点状态。
        """
        row = self.store.get(node_id)
        if row['kind'] != 'ssh' or row['revision'] != revision or not automatic and not row['enabled']:
            raise ValueError('请指定已启用且配置版本一致的远程节点')
        with self.lock:
            if self.closing:
                raise ValueError('节点服务正在关闭')
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return next(item for item in self.store.list() if item['id'] == node_id)
        activity, saved = None, False
        try:
            row = self.store.get(node_id)
            if row['revision'] != revision or json.loads(row['preparation_json'] or '{}').get('removal'):
                raise ValueError('节点配置已变化或已进入移除流程')
            installer = installer_override or NodeDeployment(self, os.environ.get('V3_DEPLOYMENT_ID', ''), os.environ.get('V3_RELEASE', ''),
                os.environ.get('V3_CONTROL_IMAGE', ''), os.environ.get('V3_ACCOUNT_IMAGE', ''))
            # 与迁移登记共用存储锁，原迁移先完成时继续保持原组件可用。
            with self.store.lock:
                connection = self.store.database()
                try:
                    migrations = connection.execute("SELECT * FROM node_migrations WHERE (source_node_id=? OR target_node_id=?) "
                        "AND phase NOT IN ('completed','cancelled')", (node_id, node_id)).fetchall()
                    previous = json.loads(row['preparation_json']) if row['preparation_json'] else {}
                    original = previous.get('original_preparation') or previous
                    agy_migration = self.store.has_agy_nodes(connection) and connection.execute(
                        "SELECT 1 FROM agy_node_migrations WHERE (source_node_id=? OR target_node_id=?) "
                        "AND phase NOT IN ('completed','cancelled')", (node_id, node_id)).fetchone()
                    if (agy_migration or any(not pristine_target_migration(dict(migration), node_id)
                            and paused_migration_record(dict(migration)) is None for migration in migrations)) and original.get('state') == 'prepared':
                        waiting = {**original, 'phase': 'waiting', 'target_release': installer.release,
                            'retry_at': time.time() + 15, 'reason': '原迁移正在进行，完成后自动同步节点组件'}
                        with connection:
                            result = connection.execute('UPDATE cluster_nodes SET preparation_json=? WHERE id=? AND revision=? AND deleted_at IS NULL',
                                (json.dumps(waiting, ensure_ascii=False), node_id, revision))
                            if result.rowcount != 1:
                                raise ValueError('节点配置已变化，请刷新后重试')
                        lock.release()
                        return next(item for item in self.store.list() if item['id'] == node_id)
                    unfinished = self._has_unfinished_maintenance(row['node_key'])
                    in_restoring = unfinished or previous.get('phase') in ('restoring', 'restoring_partial')
                    pending = {'state': 'preparing', 'phase': 'checking', 'target_release': installer.release,
                        'current_release': ((previous.get('current_release') or previous.get('release')) if in_restoring
                            else (previous.get('release') or previous.get('current_release'))),
                        'original_preparation': original}
                    if in_restoring and previous.get('account_release'):
                        pending['account_release'] = previous['account_release']
                    # 仅在首次停机前预检复制原运行发行；重入部分恢复作业时绝不回写旧 release 覆盖新运行发行。
                    if not in_restoring and original.get('state') == 'prepared':
                        for key in ('release', 'account_release', 'account_image_id', 'account_reference'):
                            if original.get(key) is not None:
                                pending[key] = original[key]
                    with connection:
                        result = connection.execute('UPDATE cluster_nodes SET preparation_json=? WHERE id=? AND revision=? AND deleted_at IS NULL',
                            (json.dumps(pending, ensure_ascii=False), node_id, revision))
                        if result.rowcount != 1:
                            raise ValueError('节点配置已变化，请刷新后重试')
                    saved = True
                finally:
                    connection.close()
            # 在返回202之前登记活动，避免HTTP结束与后台启动之间被更新器误判为空闲。
            if maintenance is not None:
                activity = UPDATE_GATE.reserve_maintenance('cluster-node-install:' + str(node_id),
                    maintenance['operation_id'], maintenance['epoch'])
            else:
                activity = UPDATE_GATE.reserve('cluster-node-install:' + str(node_id))
            result = next(item for item in self.store.list() if item['id'] == node_id)
            worker = threading.Thread(target=self._install_node, args=(installer, node_id, revision, lock, activity, maintenance, stage_only),
                name='cluster-node-install', daemon=True)
            with self.lock:
                if self.closing:
                    raise ValueError('节点服务正在关闭')
                self.install_workers[node_id] = worker
                try:
                    worker.start()
                except BaseException:
                    self.install_workers.pop(node_id, None)
                    raise
                if not automatic:
                    self._clear_install_failures(node_id)
            return result
        except BaseException:
            try:
                if saved:
                    restored = previous if activity is None else {**pending, 'state': 'failed', 'phase': 'needs_check',
                        'reason': '后台安装启动失败，请重新准备'}
                    self.store.save_preparation(node_id, revision, restored)
            finally:
                UPDATE_GATE.release_reserved(activity)
                lock.release()
            raise

    def _record_install_failure(self, node_id: int, revision: int, target_release: str | None) -> tuple[int, int]:
        """累计同配置同批次的安装失败。:param node_id: 节点。:param revision: 配置版本。:param target_release: 目标批次。:return: 次数和退避秒数。"""
        key = (node_id, revision, target_release)
        with self.lock:
            count = self.install_failures.get(key, 0) + 1
            self.install_failures[key] = count
        return count, min(60 * (2 ** (count - 1)), 300)

    def _clear_install_failures(self, node_id: int) -> None:
        """清除节点各版本的失败计数。:param node_id: 节点。:return: 无。"""
        with self.lock:
            for key in tuple(self.install_failures):
                if key[0] == node_id:
                    del self.install_failures[key]

    def _install_node(self, installer, node_id: int, revision: int, lock, activity: str | None,
                      maintenance: dict | None = None, stage_only: bool = False) -> None:
        """在原节点版本内执行安装，持久保存结果并定向释放活动。"""
        docker_pid = None
        try:
            with self.lock:
                node = self.nodes.get(node_id)
            if node is not None:
                docker_pid = node.tunnel_pid('docker')
            context = UPDATE_GATE.continue_reserved(activity) if activity is not None else nullcontext()
            with context, maintenance_scope(maintenance):
                result = (self.synchronization.install(installer, node_id, revision, maintenance=maintenance, stage_only=stage_only, activity=activity) if self.synchronization
                    else installer.prepare(node_id, revision))
                if not self.store.save_preparation(node_id, revision, result):
                    raise ValueError('安装期间节点配置已变化，请重新检查节点能力')
                self._clear_install_failures(node_id)
        except NodeImageFetchPaused:
            # 等待更新的节点保留进入下载前的持久状态，由原同步器恢复。
            pass
        except NodeSynchronizationWait as error:
            row = self.store.get(node_id)
            previous = json.loads(row['preparation_json']) if row['preparation_json'] else {}
            self.store.save_preparation(node_id, revision, {**previous, 'state': 'preparing', 'phase': 'waiting',
                'reason': str(error), 'retry_at': time.time() + 15})
        except NodeSshError as error:
            logger.warning('节点 %s 安装版本 %s SSH 暂不可达 reason_code=%s retry_in=30s', node_id, revision, error.reason)
            self._reset_docker_tunnel(node_id, docker_pid)
            previous = self.store.get(node_id)
            previous = json.loads(previous['preparation_json']) if previous['preparation_json'] else {}
            self.store.save_preparation(node_id, revision, {**previous, 'state': 'preparing', 'phase': 'waiting',
                'target_release': previous.get('target_release') or os.environ.get('V3_RELEASE'), 'retry_at': time.time() + 30,
                'reason': str(error), 'reason_code': error.reason})
        except Exception as error:
            # 先重置失效连接，原组件恢复才能通过新的 Docker 通道执行。
            self._reset_docker_tunnel(node_id, docker_pid)
            if self.synchronization is not None:
                try:
                    self.synchronization.recover_original(node_id)
                except Exception as recovery_error:
                    logger.warning('节点 %s 安装失败后恢复原组件未完成 revision=%s error_type=%s frames=%s',
                        node_id, revision, type(recovery_error).__name__, _error_frames(recovery_error))
            previous_row = self.store.get(node_id)
            previous = json.loads(previous_row['preparation_json']) if previous_row['preparation_json'] else {}
            target_release = previous.get('target_release') or os.environ.get('V3_RELEASE')
            failures, delay = self._record_install_failure(node_id, revision, target_release)
            reason = (str(error) if isinstance(error, NodeImagePreparationError)
                else '节点同步未完成，原维护与备份已保留，请重试核对原任务')
            cause_frames = _error_frames(error.__cause__) if error.__cause__ else ''
            logger.warning('节点 %s 安装版本 %s 失败 error_type=%s cause_type=%s failures=%s retry_in=%ss reason=%s frames=%s cause_frames=%s',
                node_id, revision, type(error).__name__, type(error.__cause__).__name__ if error.__cause__ else None,
                failures, delay, reason, _error_frames(error), cause_frames or None)
            next_state = {
                **previous,
                'state': 'failed',
                'phase': 'needs_check',
                'target_release': target_release,
                'retry_at': time.time() + delay,
                'reason': reason,
            }
            next_state.pop('failed_accounts', None)
            next_state.pop('restored_accounts_count', None)
            next_state.pop('total_accounts_count', None)
            next_state.pop('cli_version', None)
            if isinstance(error, NodeCliPreparationError):
                next_state['phase'] = 'prefetching_cli'
                if error.cli_version:
                    next_state['cli_version'] = error.cli_version
                next_state['reason_code'] = error.reason_code
                # 预下载失败尚未触碰任何运行容器：保留原已验证运行组件身份供前端展示与原服务接单核验。
                original = previous.get('original_preparation') or {}
                if (original.get('state') == 'prepared'
                        and not self._has_unfinished_maintenance(previous_row['node_key'])):
                    for key in ('release', 'account_release', 'account_image_id', 'account_reference'):
                        if original.get(key) is not None:
                            next_state[key] = original[key]
            elif isinstance(error, NodeAccountRestorePartialError):
                next_state['phase'] = 'restoring_partial'
                next_state['current_release'] = previous.get('current_release') or target_release
                next_state['failed_accounts'] = error.failed_accounts[:64]
                next_state['restored_accounts_count'] = error.restored_count
                next_state['total_accounts_count'] = error.total_count
            elif isinstance(error, NodeImagePreparationError) and previous.get('phase') == 'prefetching':
                # 拉取镜像出错时节点仍在原批次，保留宿主已授权且未被单号隔离的账号接单。
                next_state['phase'] = 'prefetching'
            self.store.save_preparation(node_id, revision, next_state)
        finally:
            UPDATE_GATE.release_reserved(activity)
            with self.lock:
                self.install_workers.pop(node_id, None)
                lock.release()

    def _local_observation(self) -> dict:
        info = self.local_client.info()
        memory = {}
        with Path('/proc/meminfo').open() as source:
            for line in source:
                key, value = line.split(':', 1)
                if key in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree'):
                    memory[key] = int(value.split()[0]) * 1024
        return {'state': 'reachable', 'observed_at': time.time(), 'stale': False,
            'platform': platform.system(), 'architecture': platform.machine(), 'host_cpus': os.cpu_count(),
            'memory': memory, 'disk_available_bytes': shutil.disk_usage(self.data).free,
            'docker_version': info.get('ServerVersion'), 'docker_os_type': info.get('OSType'),
            'docker_architecture': info.get('Architecture'), 'docker_cpus': info.get('NCPU'),
            'swap_limit': info.get('SwapLimit')}

    def rename(self, node_id: int, revision: int, name: str) -> dict:
        """在节点组件操作边界内更新远程节点显示名。:param node_id: 节点。:param revision: 预期版本。:param name: 已校验名称。:return: 公开节点。"""
        with self.lock:
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise ValueError('节点组件正在维护，请稍后改名')
        try:
            return self.store.rename(node_id, revision, name)
        finally:
            lock.release()

    def remove(self, node_id: int, revision: int) -> dict:
        """受理同一移除操作，实际远端清理在后台执行。:param node_id: 节点。:param revision: 页面版本。:return: 公开移除进度。"""
        with self.lock:
            if self.closing:
                raise ValueError('节点服务正在关闭')
            lock = self.operation_locks.setdefault(node_id, threading.Lock())
        if not lock.acquire(blocking=False):
            row = self.store.get(node_id)
            removal = json.loads(row['preparation_json'] or '{}').get('removal')
            if removal and revision in (removal['requested_revision'], removal['revision']):
                return self.store.public_removal(removal)
            raise ValueError('节点组件正在后台安装或维护，请等待原操作完成')
        activity, started = None, False
        try:
            active = next((row for row in self.store.list() if row['id'] == node_id), None)
            if active is not None and active['kind'] == 'ssh':
                journal = self.private_root / active['node_key'] / 'maintenance/current.json'
                if journal.exists() and json.loads(journal.read_text()).get('phase') not in ('completed', 'rolled_back', 'platform_restored'):
                    raise ValueError('节点组件维护尚未结束，请先收口原维护')
            # 先登记实际作业占用，避免平台排空跨过中央受理与后台启动之间的间隔。
            activity = UPDATE_GATE.reserve('cluster-node-remove:' + str(node_id))
            row, removal = self.store.begin_removal(node_id, revision)
            if removal['state'] == 'completed':
                return self.store.public_removal(removal)
            worker = threading.Thread(target=self._remove_node, args=(row, removal, lock, activity),
                name='cluster-node-remove', daemon=True)
            with self.lock:
                if self.closing:
                    raise ValueError('节点服务正在关闭')
                self.removal_workers[node_id] = worker
                try:
                    result = self.store.public_removal(removal)
                    worker.start()
                    started = True
                except BaseException:
                    self.removal_workers.pop(node_id, None)
                    raise
            return result
        finally:
            if not started:
                UPDATE_GATE.release_reserved(activity)
                lock.release()

    def resume_removals(self) -> None:
        """在管理服务重启后续接已受理的移除。:return: 无。"""
        if UPDATE_GATE.state()['phase'] != 'idle':
            return
        for row in self.store.list():
            if (row.get('removal') or {}).get('state') == 'removing':
                with self.lock:
                    if row['id'] in self.removal_workers:
                        continue
                try:
                    self.remove(row['id'], row['revision'])
                except (ValueError, RuntimeError):
                    continue

    def _remove_node(self, row: dict, removal: dict, lock, activity) -> None:
        node_id = row['id']

        def checkpoint(**fields):
            removal.update(fields)
            self.store.save_removal(node_id, removal)

        try:
            context = UPDATE_GATE.continue_reserved(activity) if activity is not None else nullcontext()
            with context:
                node = self.connection(node_id)
                state = json.loads(row['preparation_json'] or '{}')
                installed = state.get('state') == 'prepared' or bool(state.get('release') or state.get('current_release'))
                cleanup = NodeRemoval(node, self.docker(node_id), os.environ.get('V3_DEPLOYMENT_ID', ''), removal)
                cleanup.run(removal, installed, checkpoint)
                self.store.save_removal(node_id, {**removal, 'state': 'completed', 'phase': 'completed'})
        except Exception as error:
            if isinstance(error, (NodeSshError, NodeRemovalError)):
                reason = str(error)
            else:
                reason = '远程清理尚未确认，请核对 SSH 与 Docker 状态后重试原移除'
                logger.warning('节点 %s 移除操作 %s 中断，错误类型 %s', node_id, removal['operation_id'], type(error).__name__)
            checkpoint(state='needs_check', reason=reason)
        else:
            self._clear_install_failures(node_id)
            with self.lock:
                client = self.docker_clients.pop(node_id, None)
                node = self.nodes.pop(node_id, None)
            if client:
                client.close()
            if node:
                node.close()
                node.remove_proxy()
        finally:
            UPDATE_GATE.release_reserved(activity)
            with self.lock:
                self.removal_workers.pop(node_id, None)
                lock.release()

    def close(self) -> None:
        """服务退出时释放本对象持有的所有 SSH 进程。:return: None。"""
        with self.lock:
            self.closing = True
            workers = [*self.install_workers.values(), *self.removal_workers.values()]
        if self.synchronization is not None:
            self.synchronization.close()
        for worker in workers:
            worker.join(timeout=1)
        with self.lock:
            for client in self.docker_clients.values():
                client.close()
            self.docker_clients.clear()
            for node in self.nodes.values():
                node.close()
            self.nodes.clear()
            self.install_failures.clear()
