"""读取宿主签定的本机账号滚动更新记录。"""
import os
import time
from pathlib import Path

from system_update_contract import BUILD_RE, safe_read, strict_json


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
            or not isinstance(value.get('tui_install_nodes', {}), dict)):
        raise ValueError('账号后台更新归属无效')
    return value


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
