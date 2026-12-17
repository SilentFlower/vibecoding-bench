"""控制组件换批后恢复未变化的账号镜像，保留原角色和环境代次。"""
from __future__ import annotations

import os

from docker.errors import NotFound
from pydantic import Field, StrictStr

from account_isolation import ROLE_COLUMNS, role_container
from account_runtime import _read_json
from cli_scratchpad import restore_cli_scratchpad
from cluster_environment import EnvironmentFence
from cluster_execution import _GatewaySnapshot
from runtime_files import atomic_json


class PreservedRestart(EnvironmentFence):
    """同一已撤销隔离下的原角色恢复。

    :param expected_image_id: 当前选定账号镜像的实际ID。
    :param previous_fence: 再次停机尚未开始时，节点应持有的上一份撤销记录。
    """

    expected_image_id: StrictStr = Field(pattern=r'^sha256:[a-f0-9]{64}$')
    previous_fence: EnvironmentFence | None = None


def restart_preserved(executor, request: PreservedRestart) -> dict:
    """核对原停止证明后恢复相同账号镜像。

    :param executor: 当前已核验节点执行器。
    :param request: 原操作、环境代次及所选实际镜像。
    :return: 是否复用及原环境；镜像变化交由原生命周期重建。
    """
    if request.node_key != executor.node_key:
        raise ValueError('原角色恢复节点不一致')
    selected = executor.client.images.get(os.environ['V3_ACCOUNT_IMAGE'])
    if selected.id != request.expected_image_id:
        raise ValueError('账号镜像选择已变化')
    with executor._locked(environment_id=request.environment_id):
        connection = executor.database()
        try:
            stored = connection.execute('SELECT * FROM account_environments WHERE account_id=? AND environment_id=?',
                (request.account_id, request.environment_id)).fetchone()
        finally:
            connection.close()
        if stored is None or stored['generation'] not in (request.generation, request.generation + 1):
            raise ValueError('原角色恢复代次已变化')
        row = dict(stored)
        runtime = executor._runtime(_GatewaySnapshot(0, {}))
        try:
            root = runtime._root(row)
            marker = _read_json(root / 'runtime/node-fence.json')
            scope = request.model_dump(exclude={'expected_image_id', 'previous_fence'})
            cancelled = {'protocol': 1, **scope, 'phase': 'cancelled'}
            withdrawing = request.previous_fence is not None and marker != cancelled
            if withdrawing:
                previous = request.previous_fence.model_dump()
                ownership = {'protocol': 1, 'node_key': executor.node_key, 'account_id': request.account_id,
                    'environment_id': request.environment_id, 'revision': request.assignment_revision, 'phase': 'ready'}
                if (previous['operation_id'] == request.operation_id or row['generation'] != request.generation
                        or previous['generation'] not in (request.generation, request.generation - 1)
                        or any(previous[k] != v for k, v in scope.items() if k not in ('generation', 'operation_id'))
                        or marker != {'protocol': 1, **previous, 'phase': 'cancelled'}
                        or _read_json(root / 'runtime/node-assignment.json') != ownership
                        or row['state'] not in ('ready', 'cli_reconcile', 'stopped')):
                    raise ValueError('再次停止已开始或原环境已变化，请重新核对节点')
            elif marker != cancelled:
                raise ValueError('原角色恢复缺少同一操作停止及撤销证明')
            if row['generation'] == request.generation + 1:
                # 同一维护作业在 restoring 中断重试时，已按目标镜像完成重建的账号代次会推进 1；
                # 仅在归属、同操作撤销证明及三角色均匹配目标镜像且已运行时幂等跳过原角色复用。
                ownership = {'protocol': 1, 'node_key': executor.node_key, 'account_id': request.account_id,
                    'environment_id': request.environment_id, 'revision': request.assignment_revision, 'phase': 'ready'}
                try:
                    current_ownership = _read_json(root / 'runtime/node-assignment.json')
                    containers = {role: role_container(runtime, row, role) for role in ROLE_COLUMNS}
                except (FileNotFoundError, NotFound, ValueError):
                    raise ValueError('原角色恢复代次已变化') from None
                if row['state'] not in ('ready', 'cli_reconcile') or current_ownership != ownership:
                    raise ValueError('原角色恢复代次已变化')
                for container in containers.values():
                    container.reload()
                cli_ok = row['state'] == 'cli_reconcile' or containers['cli'].status == 'running'
                if (any(container.attrs['Image'] != selected.id for container in containers.values())
                        or containers['network'].status != 'running'
                        or containers['sender'].status != 'running'
                        or not cli_ok):
                    raise ValueError('原角色恢复代次已变化')
                return {'protocol': 1, 'node_key': executor.node_key, 'reused': False}
            containers = {role: role_container(runtime, row, role) for role in ROLE_COLUMNS}
            if any(container.attrs['Image'] != selected.id for container in containers.values()):
                if withdrawing:
                    raise ValueError('撤销停止时原角色镜像已变化')
                return {'protocol': 1, 'node_key': executor.node_key, 'reused': False}
            if runtime.environment_jobs(row['environment_id']) or runtime._execution_records(row):
                raise ValueError('原角色恢复仍有未知执行记录')
            if withdrawing:
                # 和隔离共用节点环境锁。若旧请求晚于本次启用才到达，原操作号会命中撤销记录。
                atomic_json(root / 'runtime/node-fence.json', cancelled)
                if row['state'] == 'ready' and all(container.status == 'running' for container in containers.values()):
                    return {'protocol': 1, 'node_key': executor.node_key, 'reused': True, 'environment': row}
            try:
                for role in ('network', 'cli', 'sender'):
                    container = containers[role]
                    container.reload()
                    if container.status != 'running':
                        container.start()
                    if role == 'network':
                        runtime._wait_network(row)
                    elif role == 'cli':
                        restore_cli_scratchpad(runtime, row, container)
                    container.reload()
                    if container.status != 'running':
                        raise ValueError('原账号角色尚未恢复运行')
                runtime._update(row, state='ready')
            except Exception:
                runtime._stop_environment(row)
                runtime._update(row, state='stopped')
                raise
            return {'protocol': 1, 'node_key': executor.node_key, 'reused': True,
                'environment': {**row, 'state': 'ready'}}
        finally:
            executor._release_runtime(runtime)
