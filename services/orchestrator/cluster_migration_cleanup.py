"""仅回收已确认终态迁移的传输文件。"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from stat import S_ISREG
from threading import Lock
from typing import Literal

from pydantic import Field, StrictStr

from cluster_archive import ArchiveIdentity
from cluster_deployment import node_container_name
from cluster_environment_operations import TRANSFER_CLEANUP, TRANSFER_CLEANUP_LABEL
from cluster_migrations import terminal_migration
from cluster_removal_files import _mount_id
from runtime_files import directory_fd
from system_update_contract import MANIFEST_LIMIT, strict_json
from system_update_gate import UPDATE_GATE

_ID = re.compile('[a-f0-9]{32}')
_EXPORT = re.compile('[a-f0-9]{32}\\.tar')
_DOWNLOAD = re.compile('[a-f0-9]{32}\\.download')
_INDEX = re.compile(r'\.migration-index-[a-z0-9_]{8}')
_LOCATION = ('host', 'port', 'host_key', 'data_root')
_LOG = logging.getLogger(__name__)
_SETTLED_RECHECK_SECONDS = 6 * 3600
_DEFERRED_RETRY_SECONDS = (120, 240, 480, 900)


@dataclass(frozen=True)
class _ScheduledSide:
    version: tuple
    next_check: float
    failures: int


class MigrationCleanupSchedule:
    """在终态触发和巡检间共享各侧重检时间。恢复时由原 SQLite 账本重建。"""

    def __init__(self) -> None:
        """初始化内存调度及并发认领。@return 无。"""
        self._lock = Lock()
        self._active: set[tuple[str, str]] = set()
        self._sides: dict[tuple[str, str], _ScheduledSide] = {}

    def begin(self, key: tuple[str, str], version: tuple) -> bool:
        """尝试认领到期侧。@param key 操作与方向。@param version 当前节点组件身份。@return 是否认领。"""
        with self._lock:
            previous = self._sides.get(key)
            if key in self._active or (previous and previous.version == version and time.monotonic() < previous.next_check):
                return False
            self._active.add(key)
            return True

    def finish(self, key: tuple[str, str], version: tuple, *, deferred: bool) -> None:
        """记录本侧下次检查时间。@param key 操作与方向。@param version 原组件身份。@param deferred 是否延期。@return 无。"""
        with self._lock:
            previous = self._sides.get(key)
            failures = 0
            delay = _SETTLED_RECHECK_SECONDS
            if deferred:
                if previous and previous.version == version:
                    failures = previous.failures
                delay = _DEFERRED_RETRY_SECONDS[failures]
                failures = min(failures + 1, len(_DEFERRED_RETRY_SECONDS) - 1)
            self._sides[key] = _ScheduledSide(version, time.monotonic() + delay, failures)
            self._active.remove(key)


class TransferCleanupScope(ArchiveIdentity):
    """绑定中央终态授权与节点原迁移归档。
    @param node_key 实际执行回收的节点。
    @param direction 节点在原操作中的方向。
    @param phase 原迁移已提交的终态。
    @param platform 源账号所属平台。
    """

    node_key: StrictStr = Field(pattern=r'^(local|[a-f0-9]{32})$')
    direction: Literal['export', 'import']
    phase: Literal['completed', 'cancelled']
    platform: Literal['claude', 'antigravity']

    def matches(self, value: object) -> bool:
        """比较跨版本稳定的归档归属字段。@param value 原 marker 中的归档身份。@return 是否同一归档。"""
        stable = self.model_dump(include=set(ArchiveIdentity.model_fields) - {'protocol'})
        return (isinstance(value, dict) and value.get('protocol', 1) == 1
            and value.get('platform', 'claude') == self.platform
            and all(type(value.get(key)) is type(expected) and value[key] == expected
                for key, expected in stable.items()))


class _Artifacts:
    """在已固定的数据根内查找允许回收的文件。"""

    def __init__(self, root: int, check) -> None:
        self.mount = _mount_id(root)
        self.check = check
        self.files = self.size = self.retained = 0

    @contextmanager
    def directory(self, parent: int, name: str, *, private: bool = True):
        """固定子目录并拒绝覆盖挂载。@param parent 原目录描述符。@param name 白名单名。@param private 是否仅允许所有者访问。@return 子目录描述符。"""
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            metadata = os.fstat(fd)
            if (metadata.st_uid != os.geteuid() or metadata.st_mode & (0o077 if private else 0o022)
                    or _mount_id(fd) != self.mount):
                raise ValueError('迁移回收目录权限、归属或挂载已变化')
            yield fd
        finally:
            os.close(fd)

    def marker(self, parent: int, name: str, *, owner: int | None = None) -> dict:
        """按固定描述符读取旧版或当前身份凭证。@param parent 原目录描述符。@param name 固定凭证名。@param owner 节点安装目录所有者。@return 私有 JSON。"""
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as source:
            metadata = os.fstat(source.fileno())
            if (not S_ISREG(metadata.st_mode) or metadata.st_uid not in (os.geteuid(), owner) or metadata.st_mode & 0o077
                    or metadata.st_nlink != 1 or _mount_id(source.fileno()) != self.mount):
                raise ValueError('迁移回收凭证权限、类型或归属无效')
            return strict_json(source.read(MANIFEST_LIMIT + 1))

    def unlink(self, parent: int, name: str) -> None:
        """回收已固定的单链接普通文件。@param parent 原目录描述符。@param name 白名单文件名。@return 无。"""
        try:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            return
        try:
            metadata = os.fstat(fd)
            if (not S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or metadata.st_nlink != 1 or _mount_id(fd) != self.mount):
                self.retained += 1
                return
            self.check()
            latest = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if ((latest.st_dev, latest.st_ino, latest.st_mode, latest.st_uid, latest.st_nlink)
                    != (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid, metadata.st_nlink)):
                self.retained += 1
                return
            os.unlink(name, dir_fd=parent)
            self.files += 1
            self.size += metadata.st_size
        except FileNotFoundError:
            pass
        finally:
            os.close(fd)

    def remove_empty(self, parent: int, name: str, directory: int) -> None:
        """仅收口仍是原 inode 的空目录。@param parent 上级描述符。@param name 已固定目录名。@param directory 原目录描述符。@return 无。"""
        try:
            original = os.fstat(directory)
            self.check()
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (original.st_dev, original.st_ino):
                os.rmdir(name, dir_fd=parent)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                raise

    def scan(self, directory: int, files) -> None:
        """回收匹配的归档和已登记布局的临时索引。@param directory 原目录描述符。@param files 允许删除的文件判定。@return 无。"""
        with os.scandir(directory) as entries:
            for item in entries:
                if files(item.name):
                    self.unlink(directory, item.name)
                elif _INDEX.fullmatch(item.name):
                    try:
                        with self.directory(directory, item.name) as index:
                            self.unlink(index, 'index.sqlite')
                            self.unlink(index, 'index.sqlite-journal')
                            self.remove_empty(directory, item.name, index)
                    except FileNotFoundError:
                        continue
                    except (NotADirectoryError, ValueError):
                        self.retained += 1

    def result(self) -> dict:
        """取本次实际普通文件操作统计。@return 脱敏文件数与字节数。"""
        return {'files': self.files, 'bytes': self.size, 'retained': self.retained}


def _node_artifacts(files: _Artifacts, operation: int, scope: TransferCleanupScope) -> None:
    try:
        marker = files.marker(operation, 'operation.json')
    except FileNotFoundError:
        files.retained += 1
        return
    if (marker.get('protocol', 1) != 1 or marker.get('node_key') != scope.node_key
            or marker.get('direction') != scope.direction or not scope.matches(marker.get('identity'))):
        raise ValueError('迁移回收操作凭证与中央终态不符')
    try:
        with files.directory(operation, 'exports' if scope.direction == 'export' else 'imports',
                private=scope.direction == 'export') as transfers:
            if scope.direction == 'export':
                files.scan(transfers, _EXPORT.fullmatch)
                return
            with os.scandir(transfers) as entries:
                for transfer in entries:
                    if not _ID.fullmatch(transfer.name):
                        continue
                    try:
                        with files.directory(transfers, transfer.name) as staged:
                            stage = files.marker(staged, 'stage.json')
                            archive = stage.get('archive')
                            if (stage.get('transfer_id') != transfer.name or stage.get('node_key') != scope.node_key
                                    or stage.get('target_revision') != scope.assignment_revision + 1
                                    or not isinstance(archive, dict) or not scope.matches(archive.get('identity'))):
                                files.retained += 1
                                continue
                            files.scan(staged, lambda name: name == 'environment.tar')
                    except (FileNotFoundError, NotADirectoryError, ValueError):
                        files.retained += 1
    except FileNotFoundError:
        return


def cleanup_transfer_files(data: Path, operation_id: str, check, *, scope: TransferCleanupScope | None = None) -> dict:
    """回收中央中转或原节点一个已授权终态操作。
    @param data 当前受信数据根。@param operation_id 中央持久操作 ID。
    @param check 调用方的维护门禁复核。@param scope 节点归档范围，中央中转时省略。
    @return 已回收数量、估算字节及保留条目数。
    """
    if not _ID.fullmatch(operation_id) or scope and scope.operation_id != operation_id:
        raise ValueError('迁移回收操作 ID 无效')
    root = directory_fd(data)
    try:
        files = _Artifacts(root, check)
        if scope is not None and scope.node_key != 'local':
            # 安装标记可由非 root 的 SSH 安装用户创建，归档文件仍由节点控制服务拥有。
            expected = {'protocol': 1, 'node_key': scope.node_key, 'deployment_id': scope.deployment_id}
            if files.marker(root, 'cluster-node.json', owner=os.fstat(root).st_uid) != expected:
                raise ValueError('节点回收数据根已变化')
        try:
            with files.directory(root, 'node-migrations' if scope else 'cluster-migrations', private=False) as namespace:
                with files.directory(namespace, operation_id) as operation:
                    if scope is not None:
                        _node_artifacts(files, operation, scope)
                    else:
                        with os.scandir(operation) as entries:
                            for entry in entries:
                                if entry.name == 'environment.tar' or _DOWNLOAD.fullmatch(entry.name):
                                    files.unlink(operation, entry.name)
                        files.remove_empty(namespace, operation_id, operation)
        except FileNotFoundError:
            pass
        return files.result()
    finally:
        os.close(root)


def _remote_cleanup(service, node_id: int, node: dict, scope: TransferCleanupScope, check) -> dict | None:
    name = node_container_name(scope.deployment_id, scope.node_key)
    remote = service.docker(node_id)
    control = remote.containers.get(name)
    labels = (control.attrs['Config'].get('Labels') or {})
    expected = {'vibebench.product': 'v3', 'vibebench.role': 'node-control',
        'vibebench.deployment': scope.deployment_id, 'vibebench.cluster-node': scope.node_key}
    mounts = [item for item in control.attrs['Mounts'] if item.get('Destination') == '/data']
    if (control.status != 'running' or any(labels.get(key) != value for key, value in expected.items())
            or len(mounts) != 1 or mounts[0].get('RW') is not True
            or mounts[0].get('Source') != json.loads(node['config_json'])['data_root']):
        raise ValueError('原节点控制组件归属或数据挂载已变化')
    image = remote.images.get(control.attrs['Image'])
    if (image.attrs['Config'].get('Labels') or {}).get(TRANSFER_CLEANUP_LABEL) != '1':
        return None
    check()
    result = service.connection(node_id).migration_environment(name, scope.model_dump(), TRANSFER_CLEANUP)
    expected = {'protocol': 1, 'node_key': scope.node_key,
        'deployment': scope.deployment_id, 'operation_id': scope.operation_id}
    if (any(result.get(key) != value for key, value in expected.items())
            or any(type(result.get(key)) is not int or result[key] < 0 for key in ('files', 'bytes', 'retained'))):
        raise ValueError('原节点迁移回收回执不一致')
    return result


def _node_scope(service, runtime, migration: dict, direction: str) -> tuple[dict, TransferCleanupScope]:
    side = 'source' if direction == 'export' else 'target'
    node_id = migration[side + '_node_id']
    node = service.store.get(node_id)
    source = service.store.history_identity(migration['source_node_id'])
    record = migration['record']
    execution = record.get('checkpoints', {}).get('execution', {})
    if json.loads(node['preparation_json'] or '{}').get('removal'):
        raise ValueError('原节点正在移除')
    if (execution.get(side + '_node_key', node['node_key']) != node['node_key']
            or execution.get('source_node_key', source['node_key']) != source['node_key']):
        raise ValueError('原迁移节点键已变化')
    where = execution.get(side + '_node_location')
    if where is not None:
        config = json.loads(node['config_json'])
        if where != {key: config.get(key) for key in _LOCATION}:
            raise ValueError('原迁移节点物理位置已变化')
    elif (digest := execution.get(side + '_node_config_sha256')) is not None:
        if hashlib.sha256(node['config_json'].encode()).hexdigest() != digest:
            raise ValueError('原迁移节点连接配置已变化')
    return node, TransferCleanupScope(operation_id=migration['operation_id'],
        deployment_id=runtime.deployment, source_node_key=source['node_key'], node_key=node['node_key'],
        account_id=migration['account_id'], environment_id=record['environment_id'],
        assignment_revision=record['source_revision'], direction=direction, phase=migration['phase'],
        platform='antigravity' if migration['agy'] else 'claude')


def _component_version(node: dict) -> tuple:
    saved = json.loads(node['preparation_json'] or '{}')
    original = saved.get('original_preparation') or {}
    # 节点同步进度也会写准备记录，只有实际控制组件与节点身份影响回收能力。
    return (node['node_key'], node['revision'], node['config_json'],
        saved.get('container_id') or original.get('container_id'),
        saved.get('release') or saved.get('current_release') or original.get('release'))


def cleanup_terminal_migration(service, runtime, operation_id: str, gate=UPDATE_GATE, *,
                               schedule: MigrationCleanupSchedule | None = None) -> None:
    """在各侧原锁内尽力回收，任一端失联时其它端独立推进。
    @param service 中央节点服务。@param runtime 原运行时。
    @param operation_id 原迁移操作。@param gate 中央更新门禁。
    @param schedule 与巡检共享的重检时间。@return 无。
    """
    def check():
        if gate.state()['phase'] != 'idle' or getattr(service, 'closing', False):
            raise RuntimeError('迁移回收等待原维护门禁')
    try:
        terminal = terminal_migration(service.store, operation_id)
    except Exception as error:
        _LOG.debug('终态迁移待复核 operation=%s error_type=%s', operation_id, type(error).__name__)
        return
    if terminal is None:
        return
    for side in ('central', 'export', 'import'):
        column = 'source_node_id' if side == 'export' else 'target_node_id'
        node_id = terminal[column] if side != 'central' else None
        version = (terminal['phase'], terminal['updated_at'], node_id)
        if schedule is not None and node_id is not None:
            try:
                version += _component_version(service.store.get(node_id))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, SQLiteError):
                # 原节点记录失效时仍可延后本侧，其它侧继续清理。
                pass
        key = (operation_id, side)
        if schedule is not None and not schedule.begin(key, version):
            continue
        deferred = True
        try:
            with gate.admission('background:migration-transfer-cleanup'):
                migration = terminal_migration(service.store, operation_id)
                if migration is None or migration['phase'] != terminal['phase']:
                    return
                if node_id is None:
                    result = cleanup_transfer_files(service.data, operation_id, check)
                else:
                    # 逐侧复用迁移的节点操作锁，单端失联或占锁不耽误另一端。
                    with service.migration_nodes({'source_node_id': node_id, 'target_node_id': node_id}):
                        current = terminal_migration(service.store, operation_id)
                        if current is None or current[column] != node_id:
                            continue
                        node, scope = _node_scope(service, runtime, current, side)
                        if node['kind'] == 'local':
                            lock = runtime.environment_lock(scope.environment_id)
                            if not lock.acquire(blocking=False):
                                continue
                            try:
                                result = cleanup_transfer_files(service.data, operation_id, check, scope=scope)
                            finally:
                                lock.release()
                        elif node['kind'] == 'ssh':
                            result = _remote_cleanup(service, node_id, node, scope, check)
                        else:
                            continue
                # 旧组件同样进入长周期。新的容器或发布批次会使该侧计划失效。
                deferred = result is not None and result['retained'] > 0
                if result and (result['files'] or result['retained']):
                    _LOG.info('迁移文件回收 operation=%s side=%s files=%s bytes=%s retained=%s',
                        operation_id, side, result['files'], result['bytes'], result['retained'])
        except Exception as error:
            # SQLite 终态继续作为重试来源，回收结果不写回迁移业务状态。
            _LOG.debug('迁移文件延期回收 operation=%s side=%s error_type=%s',
                operation_id, side, type(error).__name__)
        finally:
            if schedule is not None:
                schedule.finish(key, version, deferred=deferred)
