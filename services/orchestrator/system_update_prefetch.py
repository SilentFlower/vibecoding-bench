"""在可信候选维护容器内预取节点镜像，原节点角色持续运行。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from threading import Lock
from types import SimpleNamespace

from docker import DockerClient, from_env
from docker.errors import DockerException
from requests.exceptions import RequestException

from cli_preload import CliVersionPrepareError, preload_cli_on_docker, valid_cli_version
from cluster_deployment import NodeDeployment, NodeImagePreparationError
from cluster_nodes import NodeConfiguration
from cluster_ssh import NodeSshError, SshNode
from runtime_files import atomic_json, private_directory
from system_update_contract import MANIFEST_LIMIT, safe_read, strict_json
from system_update_image_records import NODE_KEY, PREFETCH_RECORD_MOUNT
from tui_direct_version import DIRECT_CLI_VERSIONS

OPERATION_LIMIT = 8 * 1024 * 1024
PROGRESS_LINE_LIMIT = 2048
_PROGRESS_LOCK = Lock()
_ALLOWED_PHASES = ('starting', 'pulling', 'fallback_ssh', 'prefetching_cli', 'ready', 'waiting', 'failed')
_ALLOWED_STRATEGIES = ('cached', 'registry', 'ssh', 'ssh_fallback')


def _emit_progress(node_id: int, name: str, phase: str, *, role: str | None = None,
                   strategy: str | None = None, duration_ms: int | None = None, reason: str | None = None) -> None:
    """向 stderr 输出单行有界脱敏 NDJSON 节点进度，供宿主实时更新事件流。

    :param node_id: 节点数字标识。
    :param name: 节点展示名称。
    :param phase: 受控阶段标识。
    :param role: 可选组件角色（control / account）。
    :param strategy: 可选传输策略。
    :param duration_ms: 可选单组件耗时毫秒。
    :param reason: 可选脱敏原因短句。
    :return: None。
    """
    if phase not in _ALLOWED_PHASES:
        return
    payload: dict = {'type': 'node_progress', 'node_id': int(node_id), 'name': str(name)[:64], 'phase': phase}
    if role in ('control', 'account'):
        payload['role'] = role
    if strategy in _ALLOWED_STRATEGIES:
        payload['strategy'] = strategy
    if isinstance(duration_ms, int) and duration_ms >= 0:
        payload['duration_ms'] = duration_ms
    if isinstance(reason, str) and reason:
        payload['reason'] = reason[:160]
    line = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    if len(line.encode('utf-8')) > PROGRESS_LINE_LIMIT:
        return
    with _PROGRESS_LOCK:
        sys.stderr.write(line + '\n')
        sys.stderr.flush()


class PrefetchCancelled(ValueError):
    """原维护操作已撤销本次材料准备。"""


def prefetch(request: dict, data: Path, sockets: Path, operation_path: Path, *, records: Path | None = None) -> dict:
    """使用原节点身份和固定目标预取材料。

    @param request 已核对发行、选择及维护操作。@param data 只读中央资料根。
    @param sockets 本维护容器自己的临时连接目录。@param operation_path 原操作目录内的记录。
    @param records 独立可写的逐角色记录根。@return 各节点的实际准备结果。
    """
    database = data / 'db.sqlite'

    def require_current():
        # 宿主原子替换记录；每次按目录重新打开，迟到启动也会看到持久撤销。
        operation = strict_json(safe_read(operation_path, OPERATION_LIMIT, private=True), OPERATION_LIMIT)
        if any(operation.get(key) != request[key] for key in ('operation_id', 'epoch', 'target_release')):
            raise ValueError('节点材料准备的维护操作归属已变化')
        if (operation.get('phase') not in ('preparing', 'prepared') or operation.get('cancel_requested') is True
                or operation.get('node_prefetch_cancelled') is True):
            raise PrefetchCancelled('本次节点材料准备已撤销')

    require_current()

    def read_nodes():
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA query_only=ON')
            if request.get('include_disabled'):
                # 兼容全停升级覆盖全部已安装受管 SSH 节点（含暂停接单节点），避免遗漏停机后才发现缺材料。
                return [dict(row) for row in connection.execute("SELECT id,node_key,name,revision,config_json,preparation_json "
                    "FROM cluster_nodes WHERE kind='ssh' AND deleted_at IS NULL ORDER BY id")]
            return [dict(row) for row in connection.execute("SELECT id,node_key,name,revision,config_json,preparation_json "
                "FROM cluster_nodes WHERE kind='ssh' AND enabled=1 AND deleted_at IS NULL ORDER BY id")]

    def read_node_cli_versions(node_id: int, account_labels: dict) -> dict[str, str | None]:
        """按目标账号镜像能力与只读中央库计算该 SSH 节点活跃 Claude 账号所需预下载 CLI 版本。

        :param node_id: 节点 ID。
        :param account_labels: 目标账号镜像标签。
        :return: ``{version: expected_sha256_or_None}`` 映射；无活跃 Claude 账号返回空字典。
        """
        if account_labels.get('vibebench.cli-install-version') != '2':
            return {}
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA query_only=ON')
            try:
                rows_cc = connection.execute(
                    "SELECT a.claude_code_version FROM accounts a "
                    "JOIN account_node_assignments b ON b.account_id=a.id "
                    "JOIN account_environments e ON e.account_id=a.id "
                    "WHERE b.node_id=? AND a.deleted_at IS NULL AND e.state='ready'",
                    (node_id,),
                ).fetchall()
            except sqlite3.Error:
                return {}
            if not rows_cc:
                return {}
            setting_row = connection.execute(
                "SELECT value FROM app_settings WHERE key='claude_code_version'"
            ).fetchone()
        versions: dict[str, str | None] = {'2.1.293': None}
        if account_labels.get('vibebench.tui-direct-protocol') == '1':
            for ver, sha in DIRECT_CLI_VERSIONS.items():
                versions[ver] = sha
        global_ver = valid_cli_version(setting_row['value']) if setting_row else None
        if global_ver and global_ver not in versions:
            versions[global_ver] = DIRECT_CLI_VERSIONS.get(global_ver)
        for item in rows_cc:
            acc_ver = valid_cli_version(item['claude_code_version'])
            if acc_ver and acc_ver not in versions:
                versions[acc_ver] = DIRECT_CLI_VERSIONS.get(acc_ver)
        return versions

    selection = request['selection']
    with closing(from_env()) as client:
        deployment = NodeDeployment(SimpleNamespace(local_client=client), request['deployment'],
            selection['control']['release'], selection['control']['reference'], selection['account']['reference'],
            account_release=selection['account']['release'])

        def prepare(row):
            require_current()
            result = {'node_id': row['id'], 'node_key': row['node_key'], 'name': row['name'],
                      'revision': row['revision'], 'phase': 'waiting', 'running': False,
                      'preparation': {'state': 'preparing', 'phase': 'waiting'}}
            saved = json.loads(row['preparation_json'] or '{}')
            if not (saved.get('release') or saved.get('current_release')):
                result['preparation']['reason'] = '节点尚未安装原组件'
                return result
            node = SshNode(row['node_key'], NodeConfiguration.model_validate(json.loads(row['config_json'])),
                           data / 'cluster-private', sockets)
            def record(image, existed):
                require_current()
                if not NODE_KEY.fullmatch(row['node_key']):
                    raise ValueError('节点材料记录身份无效')
                directory = records / row['node_key']
                private_directory(directory)
                scope = {key: request[key] for key in ('operation_id', 'epoch', 'deployment')}
                atomic_json(directory / (image['role'] + '.json'), {**scope, 'node_id': row['id'],
                    'node_key': row['node_key'], 'node_revision': row['revision'],
                    'config_sha256': hashlib.sha256(row['config_json'].encode()).hexdigest(),
                    'existed': existed, 'image': image})

            def on_progress(event: dict) -> None:
                _emit_progress(row['id'], row['name'], event.get('phase', ''),
                    role=event.get('role'), strategy=event.get('strategy'), duration_ms=event.get('duration_ms'))

            try:
                _emit_progress(row['id'], row['name'], 'starting')
                options = {'record': record, 'selection': selection} if records is not None else {}
                _, control, account = deployment.prefetch_images(node, progress=on_progress, **options)
                account_labels = (getattr(account, 'attrs', None) or {}).get('Config', {}).get('Labels') or {}
                cli_versions = read_node_cli_versions(row['id'], account_labels)
                if cli_versions:
                    require_current()
                    config_data = json.loads(row['config_json'])
                    remote_docker = DockerClient(base_url='unix://' + str(node.docker_socket()), version='auto', timeout=200)
                    try:
                        preload_cli_on_docker(
                            remote_docker,
                            account.id,
                            config_data['data_root'],
                            cli_versions,
                            label_owner=request['operation_id'],
                            on_version=lambda ver: _emit_progress(
                                row['id'], row['name'], 'prefetching_cli', reason=f'正在预下载 CLI {ver}',
                            ),
                        )
                    finally:
                        remote_docker.close()
                result.update(phase='prepared', images={'control': control.id, 'account': account.id})
                result['preparation'].update(state='prepared', phase='prefetched')
                _emit_progress(row['id'], row['name'], 'ready')
            except CliVersionPrepareError as error:
                result['phase'] = 'failed'
                result['preparation'].update(
                    state='failed',
                    phase='prefetching_cli',
                    cli_version=error.version,
                    reason_code=error.code,
                    reason=error.public_message(),
                )
                _emit_progress(row['id'], row['name'], 'failed', reason=error.public_message())
            except NodeSshError as error:
                retryable = error.reason in ('timeout', 'connection_failed')
                result['phase'] = 'waiting' if retryable else 'failed'
                result['preparation'].update(state='preparing' if retryable else 'failed',
                    phase='waiting' if retryable else 'failed', reason=str(error), reason_code=error.reason)
                _emit_progress(row['id'], row['name'], result['phase'], reason=str(error))
            except (NodeImagePreparationError, DockerException, RequestException, OSError, ValueError):
                # 底层错误可能包含SSH目标或代理，只投影稳定阶段；原角色保持原归属。
                result['phase'] = 'failed'
                result['preparation'].update(state='failed', phase='failed', reason='节点目标镜像准备未完成')
                _emit_progress(row['id'], row['name'], 'failed', reason='节点目标镜像准备未完成')
            finally:
                node.close()
            return result

        rows = read_nodes()
        # 沿原节点同步的两路资源预算预取，结果只描述材料而非运行版本。
        with ThreadPoolExecutor(max_workers=2) as executor:
            nodes = list(executor.map(prepare, rows))
        require_current()
        current = {row['id']: row for row in read_nodes()}
        for original, result in zip(rows, nodes):
            row = current.get(original['id'])
            if row is None or any(row[key] != original[key] for key in ('node_key', 'revision', 'config_json')):
                result['phase'] = 'waiting'
                result['preparation'].update(state='preparing', phase='waiting', reason='节点配置已变化，安装时重新准备')
                result.pop('images', None)
    return {key: request[key] for key in ('operation_id', 'epoch', 'target_release')} | {'nodes': nodes}


def main() -> None:
    """接收原宿主的私有标准输入并输出有界材料结果。@return 无。"""
    request = strict_json(sys.stdin.buffer.read(MANIFEST_LIMIT + 1), MANIFEST_LIMIT)
    try:
        root = Path(PREFETCH_RECORD_MOUNT)
        if root.is_symlink():
            raise ValueError('预取记录目录不能为链接')
        result = prefetch(request, Path('/data'), Path('/run/node-prefetch'), Path('/operation/operation.json'),
            records=root if root.is_dir() else None)
    except PrefetchCancelled:
        result = {key: request[key] for key in ('operation_id', 'epoch', 'target_release')} | {'cancelled': True, 'nodes': []}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
