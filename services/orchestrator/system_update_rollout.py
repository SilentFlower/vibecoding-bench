"""读取宿主签定的本机账号滚动更新记录。"""
import json
import os
import re
import time
from pathlib import Path

from system_update_connection import UnixUpdateConnection
from system_update_contract import BUILD_RE, safe_read, strict_json

REMOTE_NODE_COMPLETED_PATH = '/internal/v3/system-updates/remote-node-completed'
_NODE_KEY_RE = re.compile(r'[a-f0-9]{32}')


def local_install_sources(checkpoint: dict | None, environment_id: str, account_id: int, gateway_id: int,
                          generation: int, release: str) -> list[dict]:
    """从实际完成的本机换版回执承接连续前驱。

    :param checkpoint: 环境私有的滚动更新检查点。
    :param environment_id: 当前固定环境。
    :param account_id: 原中央账号。
    :param gateway_id: 固定网关绑定。
    :param generation: 已核对的目标代次。
    :param release: 已核对的目标发行。
    :return: 尚可能持有一小时工具回执的原代次，按换版倒序排列。
    """
    install = checkpoint.get('tui_install') if isinstance(checkpoint, dict) else None
    if (not isinstance(install, dict) or checkpoint.get('completed') is not True
            or (checkpoint.get('environment_id'), checkpoint.get('next_generation')) != (environment_id, generation)
            or (install.get('account_id'), install.get('gateway_account_id'), install.get('target_release'))
            != (account_id, gateway_id, release) or not isinstance(install.get('predecessors'), list)):
        return []
    sources = [{'generation': checkpoint.get('original_generation'), 'release_id': install.get('source_release'),
        'completed_at': checkpoint.get('completed_at')}, *install['predecessors']]
    result = []
    cutoff = time.time() - 60 * 60
    for source in sources:
        if not isinstance(source, dict):
            break
        previous, original, completed_at = (source.get(key) for key in ('generation', 'release_id', 'completed_at'))
        if (type(previous) is not int or not 0 < previous < generation or not isinstance(original, str)
                or not BUILD_RE.fullmatch(original) or type(completed_at) is not int or completed_at <= cutoff):
            break
        result.append({'generation': previous, 'release_id': original, 'completed_at': completed_at})
        generation = previous
    return result


def rollout_path(directory: Path, control_release: str) -> Path:
    """定位目标控制批次的账号记录。@param directory 宿主只读门禁目录。@param control_release 运行的控制来源。@return 受限记录路径。"""
    if not BUILD_RE.fullmatch(control_release):
        raise ValueError('账号后台更新的控制来源无效')
    return directory / f'account-rollout-{control_release}.json'


def read_rollout(directory: Path, deployment: str, control_release: str, account_release: str) -> dict | None:
    """读取当前部署与镜像组合的范围。@param directory 门禁目录。@param deployment 部署。@param control_release 控制批次。@param account_release 目标账号批次。@return 账号范围或空。"""
    path = rollout_path(directory, control_release)
    try:
        raw = safe_read(path, 8 * 1024 * 1024, private=True)
    except FileNotFoundError:
        return None
    value = strict_json(raw, 8 * 1024 * 1024)
    if (value.get('schema_version') != 1 or value.get('deployment') != deployment
            or value.get('control_release') != control_release or value.get('account_release') != account_release
            or not isinstance(value.get('environments'), dict)
            or not isinstance(value.get('stopped_environments', {}), dict)
            or not isinstance(value.get('rebuilt_environments', {}), dict)
            or not isinstance(value.get('tui_install_nodes', {}), dict)
            or not isinstance(value.get('remote_nodes', {}), dict)):
        raise ValueError('账号后台更新归属无效')
    return value


def remote_node_rollout(runtime, node_key: str) -> dict | None:
    """读取宿主签发的指定远端节点预热/滚动放行记录（中央编排仅只读消费，不写门禁目录）。
    @param runtime 中央运行时或省略时读取环境变量。@param node_key 32 位节点键。
    @return 匹配的远端节点放行记录或 None。
    """
    directory = os.environ.get('V3_UPDATE_GATE_DIR')
    release = runtime.release_id if runtime else os.environ.get('V3_RELEASE')
    if not directory or not release or not isinstance(node_key, str) or not _NODE_KEY_RE.fullmatch(node_key):
        return None
    deployment = runtime.deployment if runtime else os.environ.get('V3_DEPLOYMENT_ID', '')
    account_release = (
        getattr(runtime, 'account_release_id', release)
        if runtime
        else os.environ.get('V3_ACCOUNT_RELEASE') or release
    )
    try:
        record = read_rollout(Path(directory), deployment, release, account_release)
    except (OSError, ValueError):
        return None
    if not record:
        return None
    nodes = record.get('remote_nodes')
    entry = nodes.get(node_key) if isinstance(nodes, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get('environments'), dict):
        return None
    return entry


def remote_node_environment_rollout(runtime, node_key: str, environment_id: str) -> dict | None:
    """查询指定远端节点上单个环境的预热/滚动放行来源。
    @param runtime 中央运行时或 None。@param node_key 节点键。@param environment_id 环境 ID。
    @return 匹配的环境放行项或 None。
    """
    node_entry = remote_node_rollout(runtime, node_key)
    if not node_entry:
        return None
    env = node_entry['environments'].get(environment_id)
    return env if isinstance(env, dict) else None


def build_node_rollout_record(
    deployment: str,
    operation_id: str,
    epoch: str,
    control_release: str,
    account_release: str,
    target_image_id: str,
    environments: dict,
) -> dict:
    """构造与本机宿主完全一致的标准 account-rollout 记录，供远端 node-control 直接复用既有核验链。
    @param deployment 部署 ID。@param operation_id 维护作业 ID。@param epoch 维护代次标识。
    @param control_release 目标控制批次。@param account_release 目标账号批次。
    @param target_image_id 目标账号镜像 ID。@param environments 旧环境完整来源字典。
    @return 标准 schema_version=1 的 rollout 字典。
    """
    return {
        'schema_version': 1,
        'deployment': deployment,
        'operation_id': operation_id,
        'epoch': epoch,
        'control_release': control_release,
        'account_release': account_release,
        'target_image_id': target_image_id,
        'environments': environments,
        'stopped_environments': {},
        'rebuilt_environments': {},
        'tui_install_nodes': {},
    }


def notify_remote_node_completed(deployment: str, node_key: str, control_release: str) -> bool:
    """远端节点滚动收口后经 updater.sock 通知宿主更新器移除中央门禁目录中的 remote_nodes 项。
    @param deployment 部署 ID。@param node_key 已收口的 32 位节点键。@param control_release 控制批次。
    @return 成功送达并由宿主更新器确认时返回 True。
    """
    socket_dir = os.environ.get('V3_UPDATE_SOCKET_DIR')
    if not socket_dir or not _NODE_KEY_RE.fullmatch(node_key or '') or not BUILD_RE.fullmatch(control_release or ''):
        return False
    directory = Path(socket_dir)
    try:
        token = safe_read(directory / 'token', 128, private=True).decode().strip()
        if not re.fullmatch('[a-f0-9]{64}', token):
            return False
        body = json.dumps({
            'deployment': deployment,
            'node_key': node_key,
            'control_release': control_release,
        }).encode('utf-8')
        connection = UnixUpdateConnection(directory / 'updater.sock')
        try:
            connection.request(
                'POST',
                REMOTE_NODE_COMPLETED_PATH,
                body=body,
                headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
            )
            response = connection.getresponse()
            response.read(8192)
            return response.status == 200
        finally:
            connection.close()
    except (OSError, ValueError):
        return False


def tui_install_record(runtime=None) -> dict | None:
    """读取当前安装授权。@param runtime 已核对的中央运行时，省略时采用实际服务配置。@return 安装范围或空。"""
    directory = os.environ.get('V3_UPDATE_GATE_DIR')
    release = runtime.release_id if runtime else os.environ.get('V3_RELEASE')
    if not directory or not release:
        return None
    deployment = runtime.deployment if runtime else os.environ.get('V3_DEPLOYMENT_ID', '')
    account_release = getattr(runtime, 'account_release_id', release) if runtime else os.environ.get('V3_ACCOUNT_RELEASE') or release
    record = read_rollout(Path(directory), deployment, release, account_release)
    return record if record is not None and 'tui_install_nodes' in record else None


def tui_install_node(record: dict, row: dict) -> dict | None:
    """按固定节点及配置版本取安装授权。@param record 宿主记录。@param row 当前节点。@return 原节点来源或空。"""
    node = record['tui_install_nodes'].get(str(row['id']))
    if (node and node['node_key'] == row['node_key'] and node['revision'] == row['revision']):
        return node
    return None


def tui_install_scope(record: dict, row: dict, *, node_id: int | None = None) -> dict:
    """构造旧角色的排他许可范围。@param record 宿主记录。@param row 原环境。@param node_id 原 SSH 节点或空。@return 冻结许可输入。"""
    return {'operation_id': record['operation_id'], 'epoch': record['epoch'], 'node_id': node_id,
        'environment_id': row['environment_id'], 'generation': row['generation']}
