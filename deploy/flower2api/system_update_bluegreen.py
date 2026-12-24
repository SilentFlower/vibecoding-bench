"""控制面零停机蓝绿切流、独立槽位健康验收与蓝组自然排空编排模块。"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from source_layout import source_path

# 与 system_update_database.py 保持一致，确保独立宿主 `python -I` 能定位编排共享模块。
sys.path.insert(0, str(source_path(Path(__file__).resolve().parents[2], 'orchestrator')))
from manage import _container_image_matches
from runtime_files import atomic_json
from runtime_names import account_container_prefix, deployment_network_names
from system_update_contract import safe_read, strict_json, validate_migration_plan
from system_update_database import DATABASES, create_snapshot
from system_update_gate import CONTROL_HEALTH_TIMEOUT_SECONDS, INGRESS_UPSTREAM_FILE, read_ingress_upstream


CONTROL_BLUEGREEN_LABEL = 'vibebench.control-bluegreen'
BLUE_DRAIN_GRACE_SECONDS = 300.0
DEFAULT_INGRESS_HOLD_MS = 5000
DEFAULT_BLUE_DRAIN_HOLD_MS = 4000
_LONG_TASK_PREFIXES = (
    'cli:', 'job:cli:', 'project:', 'job:project:',
    'node-migration:', 'job:node-migration:',
    'login:', 'job:login:', 'remote-cli:', 'job:remote-cli:',
    'remote-continue:', 'job:remote-continue:',
    'cluster-node-install:', 'job:cluster-node-install:',
    'cluster-node-remove:', 'job:cluster-node-remove:',
)
# 仅 @background_activity 装饰的短周期后台巡检（如 QuotaGuard.tick / OAuthRefreshScheduler._tick）
# 可随 slot-drain 自然收口并由切前 wait_source_orchestrator_quiesced 实证等零；
# 写管理请求（http:management）、NodeJobThread（job:node-background）与定时批任务（scheduler:*）均继续严格拦截。
_TRANSIENT_BACKGROUND_PREFIXES = ('background:',)
# 更新页只读轮询（environment_sources）短暂持有环境锁时，_rollout_environment 非阻塞取锁失败返回的瞬时阻断文案。
TRANSIENT_ENV_LOCK_BLOCKER = '环境正在维护，镜像归属待核对'


class FallbackToOfflinePath(RuntimeError):
    """在线热备后检测到数据库迁移台账漂移，提示调用方无损转入既有离线迁移路径。"""


def opposite_slot(slot: str) -> str:
    """返回对偶蓝绿槽位名称。

    :param slot: 当前槽位（`blue` 或 `green`）。
    :return: 对偶槽位名。
    """
    if slot not in ('blue', 'green'):
        raise ValueError('蓝绿槽位名称无效')
    return 'green' if slot == 'blue' else 'blue'


def supports_bluegreen_images(before_labels: dict, after_labels: dict) -> bool:
    """核对新旧控制镜像是否均声明支持控制面零停机蓝绿切流。

    :param before_labels: 当前运行控制镜像标签。
    :param after_labels: 候选控制镜像标签。
    :return: 双端均带 `vibebench.control-bluegreen="1"` 时为 True。
    """
    return (
        isinstance(before_labels, dict)
        and isinstance(after_labels, dict)
        and before_labels.get(CONTROL_BLUEGREEN_LABEL) == '1'
        and after_labels.get(CONTROL_BLUEGREEN_LABEL) == '1'
    )


def zero_ddl_migrations_required(
    data_root: Path,
    operation: dict,
    selected: dict,
    plan: dict | None,
    *,
    database_dir: Path | None = None,
) -> bool:
    """只读核对签名迁移计划与当前实时库（或在线备份库）台账，证实零 DDL 迁移。

    :param data_root: 本部署数据根目录。
    :param operation: 当前更新操作记录。
    :param selected: 目标安装选择。
    :param plan: 已验签的迁移计划（schema 2 必填）。
    :param database_dir: 可选在线热备目录；传入时改为校验该目录内独立 SQLite 文件。
    :return: 确认零 DDL 迁移需求时为 True；任一不匹配返回 False。
    """
    if operation.get('action') != 'install':
        return False
    original_release = operation['original']['release']
    target_release = selected['release']
    for name in ('bench', 'gateway'):
        if (original_release['data_compatibility'][name]['contract']
                != target_release['data_compatibility'][name]['contract']):
            return False
    if target_release.get('schema_version') == 2:
        if not isinstance(plan, dict):
            return False
        for name, relative in DATABASES.items():
            entry = (plan.get('databases') or {}).get(name)
            if not isinstance(entry, dict):
                return False
            expected = [(step['id'], step['version'], step['checksum']) for step in entry.get('steps', ())]
            path = (database_dir / (name + '.sqlite')) if database_dir is not None else (data_root / relative)
            if not path.is_file():
                return False
            uri = 'file:' + quote(str(path), safe='/') + ('?mode=ro&immutable=1' if database_dir is not None else '?mode=ro')
            try:
                with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as connection:
                    rows = connection.execute(
                        'SELECT migration_id,version,checksum FROM system_schema_migrations ORDER BY version'
                    ).fetchall()
            except sqlite3.Error:
                return False
            if rows != expected:
                return False
    return True


def orchestrator_has_long_tasks(snapshot: dict) -> bool:
    """判断蓝组编排是否存在会阻塞蓝绿交接的活跃长任务（CLI/project/migration/login）。

    注意：`system_updates.py:runtime_snapshot` 将门禁字段直接展开在顶层（`control_active` / `activities`），
    同时兼容嵌套 `gate` 结构；网关上的在途 API/SSE/WS 请求不计入编排长任务，切流期间 100% 保持流动。
    纯短周期后台巡检（`@background_activity`，如 `background:QuotaGuard.tick`）在切流发 `slot-drain` 后
    会自然退出并由 `wait_source_orchestrator_quiesced` 实证等零，不应误阻断蓝绿切流；
    若 `activities` 明细不足以覆盖 `control_active` 或含任意非 `background:` 控制活动，仍严格 fail-closed 拦截。
    :param snapshot: 编排 `runtime_snapshot` 响应。
    :return: 存在活跃长任务或无法排除未知控制活动时为 True。
    """
    if not isinstance(snapshot, dict):
        return True
    gate = snapshot.get('gate') if isinstance(snapshot.get('gate'), dict) else snapshot
    control_active = snapshot.get('control_active')
    if control_active is None:
        control_active = gate.get('control_active')
    activities = snapshot.get('activities')
    if activities is None:
        activities = gate.get('activities')
    if activities is None:
        activities = []
    if not isinstance(activities, (list, tuple)):
        return True
    non_stream: list[str] = []
    for item in activities:
        if not isinstance(item, str):
            return True
        if item.startswith(_LONG_TASK_PREFIXES):
            return True
        if not item.startswith('job:node-stream:'):
            non_stream.append(item)
    active_count = int(control_active or 0)
    if active_count > 0:
        # 必须逐条核对全部 control_active 均有可信明细且全为短周期后台巡检，
        # 避免漏报未知活动（如 activities 为空）或放过写管理请求与节点后台作业。
        if len(non_stream) < active_count:
            return True
        if not all(item.startswith(_TRANSIENT_BACKGROUND_PREFIXES) for item in non_stream):
            return True
    for env in snapshot.get('environments') or ():
        if env.get('blockers'):
            return True
    return False


def has_only_transient_env_lock_blockers(snapshot: dict) -> bool:
    """判定快照是否仅因更新页只读轮询导致的瞬时环境锁竞争而暂时阻塞，不存在其他长任务或真实故障。

    :param snapshot: 编排 `runtime_snapshot` 响应。
    :return: 仅存在瞬时环境锁竞争阻断、值得有界短重读复判时为 True。
    """
    if not isinstance(snapshot, dict):
        return False
    blockers: list = []
    for env in snapshot.get('environments') or ():
        if not isinstance(env, dict):
            return False
        env_blockers = env.get('blockers') or ()
        if not isinstance(env_blockers, (list, tuple)):
            return False
        blockers.extend(env_blockers)
    if not blockers or not all(item == TRANSIENT_ENV_LOCK_BLOCKER for item in blockers):
        return False
    return not orchestrator_has_long_tasks({**snapshot, 'environments': []})


def wait_source_orchestrator_quiesced(
    backend,
    source_slot: str,
    *,
    timeout: float = 5.0,
    poll_interval: float = 0.1,
) -> None:
    """等待并实证确认原槽位编排新调度及非流活动（含预取中的长任务）已完全静止，严禁未静止时盲目交接。

    :param backend: `HostDeployment` 实例。
    :param source_slot: 已置入排空态的原槽位名。
    :param timeout: 最长等待秒数。
    :param poll_interval: 轮询间隔秒数。
    :return: None；超时仍未确认静止时抛出 RuntimeError。
    """
    deadline = time.monotonic() + max(0.2, timeout)
    last_error: str | None = None
    while time.monotonic() < deadline:
        controls = backend.slot_controls(source_slot, require_both=False)
        orch = controls.get('orchestrator')
        if not orch or not (orch.get('State') or {}).get('Running'):
            # 原编排容器已确认物理停止，无后台调度所有权冲突。
            return
        try:
            status = backend.slot_request(source_slot, 'orchestrator', '/internal/standby/ready', timeout=2.0)
            # 同步核验 activities：node_image_fetch 期间控制计数会临时扣除，但 activities 仍保留真实节点安装项，
            # 仅允许远端转发流（job:node-stream:*）存活，任何其他非流活动都意味着旧编排尚未真正静止。
            raw_activities = status.get('activities') if 'activities' in status else ()
            if isinstance(raw_activities, (list, tuple)):
                non_stream = [
                    item for item in raw_activities
                    if not (isinstance(item, str) and item.startswith('job:node-stream:'))
                ]
            else:
                non_stream = ['<invalid-activities>']
            if int(status.get('control_active') or 0) == 0 and status.get('draining') is True and not non_stream:
                return
            last_error = (
                f"control_active={status.get('control_active')}, draining={status.get('draining')}"
                + (f', non_stream={non_stream[:4]}' if non_stream else '')
            )
        except Exception as error:
            last_error = type(error).__name__
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    raise RuntimeError(f'原槽位 {source_slot} 编排后台调度尚未确认静止（{last_error or "timeout"}），进入前向对账')


def reconcile_bluegreen_commit(backend, operation: dict, selected: dict) -> tuple[str, str]:
    """蓝绿提交点（`release_started=True`）后中断的幂等前向恢复：绝不回滚，补齐切流与后台交接。

    :param backend: `HostDeployment` 实例。
    :param operation: 已持久 `release_started=True` 的蓝绿操作记录。
    :param selected: 目标选择记录。
    :return: `(source_slot, target_slot)` 供调用方继续后台旧槽排空。
    """
    bg = operation.get('bluegreen') or {}
    source_slot = bg.get('source_slot')
    target_slot = bg.get('target_slot')
    if source_slot not in ('blue', 'green') or target_slot not in ('blue', 'green') or source_slot == target_slot:
        raise ValueError('蓝绿前向恢复缺少有效槽位归属')

    # 1. 核验候选目标槽运行目标控制镜像；必要时重新确保 serving 已激活。
    images = backend.verify_images(selected['selection'])
    controls = backend.slot_controls(target_slot, require_both=True)
    expected_control = {**selected['selection']['control'], 'digest': selected['selection']['control']['config_digest']}
    for role, control in controls.items():
        if (control.get('State') or {}).get('Status') != 'running' or not _container_image_matches(
            control['Image'], images['control']['Id'], expected_control
        ):
            raise ValueError(f'前向恢复核验目标槽 {target_slot} {role} 镜像或运行态失败')
    for role in ('gateway', 'orchestrator'):
        status = backend.slot_request(target_slot, role, '/internal/standby/ready', timeout=5.0)
        if status.get('stage') == 'standby':
            backend.slot_request(target_slot, role, '/internal/standby/activate-serving', {})

    # 2. 若 candidate.env 与 ingress-upstream.json 尚未落盘目标槽，幂等补齐。
    current_upstream = read_ingress_upstream(backend.gate)
    if not current_upstream or current_upstream.get('active_slot') != target_slot:
        candidate_path = backend.root / 'operations' / operation['operation_id'] / 'candidate.env'
        candidate = safe_read(candidate_path, private=True).decode()
        backend.commit_bluegreen_env_and_upstream(candidate, source_slot=source_slot, target_slot=target_slot)

    # 3. 核对 v3-ingress 实际上游；若尚未切向目标槽，幂等补发 /_ingress/switch。
    target_upstream = f'http://gateway-{target_slot}:5674'
    ingress_status = backend.ingress_request('/_ingress/status', timeout=5.0)
    if ingress_status.get('active_upstream') != target_upstream or ingress_status.get('holding') is True:
        backend.ingress_request('/_ingress/switch', {'upstream': target_upstream})

    # 4. 切流确认后幂等将存活旧槽置为持久排空，确认旧编排静止后再激活新槽后台循环。
    old_controls = backend.slot_controls(source_slot, require_both=False)
    for role, path in (
        ('gateway', '/admin/runtime/system-update/slot-drain'),
        ('orchestrator', '/internal/slot-drain'),
    ):
        container = old_controls.get(role)
        if container and (container.get('State') or {}).get('Running'):
            backend.slot_request(
                source_slot, role, path,
                {'drain_hold_ms': DEFAULT_BLUE_DRAIN_HOLD_MS, 'persistent': True},
            )
    wait_source_orchestrator_quiesced(backend, source_slot, timeout=10.0)
    backend.slot_request(target_slot, 'gateway', '/internal/standby/activate-background', {})
    backend.slot_request(target_slot, 'orchestrator', '/internal/standby/activate-background', {})
    return source_slot, target_slot


def container_bridge_ip(container: dict, deployment: str) -> str:
    """提取容器在部署专属桥接网络中的 IPv4 地址。

    :param container: Docker inspect 对象。
    :param deployment: 部署标识。
    :return: 规范 IPv4 地址字符串。
    """
    attached = (container.get('NetworkSettings') or {}).get('Networks') or {}
    networks = [name for name in deployment_network_names(deployment) if name in attached]
    if len(networks) != 1:
        raise ValueError('控制服务的部署网络缺失或存在歧义')
    raw = attached[networks[0]].get('IPAddress')
    if not raw:
        raise ValueError('控制容器网桥 IP 尚未就绪')
    return str(ipaddress.IPv4Address(raw))


def slot_controls(
    docker_fn,
    deployment: str,
    data_root: Path,
    slot: str | None = None,
    *,
    require_both: bool = True,
) -> dict:
    """按部署、角色与可选蓝绿槽位标签查询控制容器，校验 `/data` 挂载一致性。

    :param docker_fn: Docker CLI 调用边界。
    :param deployment: 部署标识。
    :param data_root: 本部署数据根目录。
    :param slot: 指定 `'blue'` / `'green'`，或 `None` 表示匹配当前唯一单槽。
    :param require_both: 是否要求同时存在 `gateway` 与 `orchestrator`。
    :return: `{'gateway': inspect_obj, 'orchestrator': inspect_obj}`。
    """
    args = [
        'ps', '-a', '--no-trunc',
        '--filter', 'label=vibebench.product=v3',
        '--filter', 'label=vibebench.deployment=' + deployment,
    ]
    if slot is not None:
        args.extend(['--filter', 'label=vibebench.slot=' + slot])
    args.extend(['--format', '{{.ID}} {{.Label "vibebench.role"}}'])
    records = docker_fn(*args)
    ids = [
        identifier
        for identifier, _, role in (line.partition(' ') for line in records.splitlines())
        if role in ('gateway', 'orchestrator')
    ]
    objects = json.loads(docker_fn('inspect', *ids)) if ids else []
    result = {}
    for item in objects:
        labels = (item.get('Config') or {}).get('Labels') or {}
        role = labels.get('vibebench.role')
        if role not in ('gateway', 'orchestrator'):
            continue
        if slot is not None and labels.get('vibebench.slot') != slot:
            continue
        if role in result:
            raise ValueError('部署控制服务角色不唯一')
        expected = data_root / ('gateway' if role == 'gateway' else 'bench')
        if not any(
            mount.get('Source') == str(expected) and mount.get('Destination') == '/data'
            for mount in item.get('Mounts', [])
        ):
            raise ValueError('部署控制服务数据挂载不匹配')
        result[role] = item
    if require_both and set(result) != {'gateway', 'orchestrator'}:
        raise ValueError('部署控制服务缺失')
    return result


def ingress_container(docker_fn, deployment: str, *, include_stopped: bool = False) -> dict | None:
    """查找当前部署的内置 `v3-ingress` 入口代理容器。

    :param docker_fn: Docker CLI 调用边界。
    :param deployment: 部署标识。
    :param include_stopped: 为 True 时包含未启动的 `Created`/`Exited` 容器，供失败回滚彻底清理。
    :return: `ingress` 容器 inspect 对象；不存在或未满足运行要求时返回 None。
    """
    records = docker_fn(
        'ps', '-a', '--no-trunc',
        '--filter', 'label=vibebench.product=v3',
        '--filter', 'label=vibebench.deployment=' + deployment,
        '--filter', 'label=vibebench.role=ingress',
        '--format', '{{.ID}}',
    )
    ids = [line.strip() for line in records.splitlines() if line.strip()]
    if not ids:
        return None
    if len(ids) > 1:
        raise ValueError('部署入口代理容器不唯一')
    item = json.loads(docker_fn('inspect', ids[0]))[0]
    if not include_stopped and not (item.get('State') or {}).get('Running'):
        return None
    return item


def slot_request(
    opener,
    root: Path,
    values: dict,
    container: dict,
    deployment: str,
    service: str,
    path: str,
    body: dict | None = None,
    timeout: float = 15.0,
) -> dict:
    """直连指定槽位容器网桥 IP 发送内部控制请求，绕过外层 `v3-ingress` 路由。

    :param opener: urllib opener（禁用系统代理）。
    :param root: 独立更新目录根。
    :param values: 部署私有环境变量。
    :param container: 目标容器 inspect 对象。
    :param deployment: 部署标识。
    :param service: `'gateway'` 或 `'orchestrator'`。
    :param path: 请求路径。
    :param body: 可选 JSON 请求体（非 None 时发 POST，None 时发 GET）。
    :param timeout: 超时秒数。
    :return: 严格解析后的 JSON 对象。
    """
    address = container_bridge_ip(container, deployment)
    port = 5674 if service == 'gateway' else 8000
    internal_token = values['V3_INTERNAL_TOKEN']
    update_token = safe_read(root / 'socket/token', 128, private=True).decode().strip()
    if service == 'gateway' and path == '/admin/runtime/system-update/status':
        bearer = values['V3_ADMIN_PASSWORD']
    else:
        bearer = internal_token
    headers = {
        'Authorization': 'Bearer ' + bearer,
        'Content-Type': 'application/json',
        'X-V3-Service-Token': internal_token,
        'X-V3-Update-Token': update_token,
    }
    data = json.dumps(body).encode() if body is not None else None
    request = Request(f'http://{address}:{port}{path}', data=data, headers=headers)
    with opener.open(request, timeout=timeout) as response:
        return strict_json(response.read(131073))


def ingress_request(
    opener,
    root: Path,
    values: dict,
    ingress: dict,
    deployment: str,
    path: str,
    body: dict | None = None,
    timeout: float = 10.0,
) -> dict:
    """直连 `v3-ingress` 内部管理端口（`:5675`）执行状态查询、暂存、切流或撤销暂存。

    :param opener: urllib opener（禁用系统代理）。
    :param root: 独立更新目录根。
    :param values: 部署私有环境变量。
    :param ingress: 运行中 `ingress` 容器 inspect 对象。
    :param deployment: 部署标识。
    :param path: 管理接口路径（如 `/_ingress/status`）。
    :param body: 可选 JSON 请求体（None 发 GET，否则发 POST）。
    :param timeout: 超时秒数。
    :return: 严格解析后的 JSON 对象。
    """
    address = container_bridge_ip(ingress, deployment)
    update_token = safe_read(root / 'socket/token', 128, private=True).decode().strip()
    headers = {
        'Authorization': 'Bearer ' + values['V3_INTERNAL_TOKEN'],
        'Content-Type': 'application/json',
        'X-V3-Update-Token': update_token,
    }
    data = json.dumps(body).encode() if body is not None else None
    request = Request(f'http://{address}:5675{path}', data=data, headers=headers)
    with opener.open(request, timeout=timeout) as response:
        return strict_json(response.read(131073))


def write_ingress_upstream(
    gate_dir: Path,
    *,
    active_slot: str,
    draining_slot: str | None,
    draining_gateway_url: str | None,
    activation_epoch: int,
) -> dict:
    """原子更新 `/run/v3-updates/gate/ingress-upstream.json` 持久槽位路由记录。

    :param gate_dir: 宿主门禁目录路径。
    :param active_slot: 当前权威活跃槽位（`blue` / `green`）。
    :param draining_slot: 正在排空的旧槽位或 None。
    :param draining_gateway_url: 正在排空的旧网关网桥直连 URL 或 None。
    :param activation_epoch: 单调递增的激活代次。
    :return: 写入落盘的记录对象。
    """
    if active_slot not in ('blue', 'green'):
        raise ValueError('活跃槽位名称无效')
    record = {
        'schema_version': 1,
        'active_slot': active_slot,
        'active_gateway_url': f'http://gateway-{active_slot}:5674',
        'draining_slot': draining_slot,
        'draining_gateway_url': draining_gateway_url,
        'activation_epoch': int(activation_epoch),
    }
    atomic_json(gate_dir / INGRESS_UPSTREAM_FILE, record)
    return record


def refresh_local_account_firewall(
    docker_fn,
    deployment: str,
    data_root: Path,
    control_containers: list[dict],
    *,
    timeout: int = 10,
) -> set[str]:
    """原子刷新本机全部运行中 `account-network` 容器的 `v3-network-guard` 管理 IP 白名单。

    切流前授权 `{bridge_gw} ∪ blue_ips ∪ green_ips` 并集使绿组可直连在途账号；
    蓝组退场后收敛回 `{bridge_gw} ∪ green_ips`。
    :param docker_fn: Docker CLI 调用边界。
    :param deployment: 部署标识。
    :param data_root: 本部署数据根目录。
    :param control_containers: 需要放行的控制容器 inspect 列表。
    :param timeout: 单容器执行超时秒数。
    :return: 本次写入的合法管理 IP 集合。
    """
    target, _ = deployment_network_names(deployment)
    network = json.loads(docker_fn('network', 'inspect', target))[0]
    labels = network.get('Labels') or {}
    if labels.get('vibebench.product') != 'v3' or labels.get('vibebench.deployment') != deployment:
        raise ValueError('目标网络归属无效')
    managers = {
        str(ipaddress.IPv4Address(item['Gateway']))
        for item in network.get('IPAM', {}).get('Config') or []
        if item.get('Gateway')
    }
    for container in control_containers:
        if (container.get('State') or {}).get('Running'):
            address = ((container.get('NetworkSettings') or {}).get('Networks') or {}).get(target, {}).get('IPAddress')
            if address:
                managers.add(str(ipaddress.IPv4Address(address)))
    if not managers:
        raise ValueError('蓝绿防火墙管理地址集合为空')
    encoded = json.dumps(sorted(managers))
    database = data_root / 'bench/db.sqlite'
    if not database.is_file():
        return managers
    with closing(sqlite3.connect('file:' + quote(str(database), safe='/') + '?mode=ro', uri=True, timeout=5.0)) as connection:
        rows = connection.execute(
            'SELECT environment_id, network_container_id FROM account_environments WHERE network_container_id IS NOT NULL'
        ).fetchall()
    valid_prefixes = tuple(account_container_prefix(deployment, legacy=old) for old in (False, True))
    for environment_id, identifier in rows:
        if not identifier:
            continue
        present = docker_fn('ps', '-aq', '--filter', 'id=' + identifier).split()
        if not present:
            continue
        item = json.loads(docker_fn('inspect', identifier))[0]
        if not (item.get('State') or {}).get('Running'):
            continue
        item_labels = (item.get('Config') or {}).get('Labels') or {}
        name = item.get('Name', '').lstrip('/')
        if (item_labels.get('vibebench.product') != 'v3'
                or item_labels.get('vibebench.deployment') != deployment
                or item_labels.get('vibebench.role') != 'account-network'
                or item_labels.get('vibebench.environment') != environment_id
                or not name.startswith(valid_prefixes)):
            continue
        docker_fn(
            'exec', '--env', 'V3_MANAGEMENT_ADDRESSES=' + encoded, identifier,
            'python3', '/usr/local/bin/v3-network-guard', timeout=timeout,
        )
    return managers


def wait_slot_standby_ready(
    backend,
    slot: str,
    deadline: float,
) -> dict:
    """轮询目标槽位 `gateway-{slot}` 与 `orchestrator-{slot}` 的 `/internal/standby/ready` 直到就绪。

    :param backend: `HostDeployment` 实例。
    :param slot: 目标槽位名（`blue` / `green`）。
    :param deadline: 单调时钟截止时刻。
    :return: 双端最新就绪回执。
    """
    results: dict[str, dict] = {}
    attempts = 0
    while time.monotonic() < deadline:
        attempts += 1
        controls = backend.slot_controls(slot, require_both=False)
        for role in ('gateway', 'orchestrator'):
            if role in results:
                continue
            container = controls.get(role)
            if not container or not (container.get('State') or {}).get('Running'):
                continue
            try:
                timeout = min(5.0, max(0.5, deadline - time.monotonic()))
                reply = backend.slot_request(slot, role, '/internal/standby/ready', timeout=timeout)
                if reply.get('ready') is True:
                    results[role] = reply
            except (HTTPError, URLError, OSError, ValueError, RuntimeError, HTTPException, subprocess.TimeoutExpired):
                continue
        if set(results) == {'gateway', 'orchestrator'}:
            return results
        time.sleep(0.15 if attempts <= 15 else 0.5)
    raise TimeoutError(f'蓝绿候选槽 {slot} 待机预热超时')


def verify_slot_health(
    backend,
    slot: str,
    operation: dict,
    selected: dict,
    plan: dict | None = None,
) -> dict:
    """独立蓝绿槽位健康验收（不调用离线 `_settled()` / `drained()`）。

    核验：目标镜像真实运行匹配、只读 `metadata()` 账号身份与库结构零破坏、
    schema 2 迁移台账与计划一致、双端处于 `serving`/`active` 阶段。
    :param backend: `HostDeployment` 实例。
    :param slot: 待验收槽位名。
    :param operation: 持久更新操作。
    :param selected: 目标选择记录。
    :param plan: 已验签迁移计划（可选，缺失时按 release 读取校验）。
    :return: 双端槽位状态回执。
    """
    images = backend.verify_images(selected['selection'])
    controls = backend.slot_controls(slot, require_both=True)
    expected_control = {**selected['selection']['control'], 'digest': selected['selection']['control']['config_digest']}
    for role, control in controls.items():
        if (control.get('State') or {}).get('Status') != 'running' or not _container_image_matches(
            control['Image'], images['control']['Id'], expected_control
        ):
            raise ValueError(f'蓝绿槽位 {slot} {role} 镜像或运行状态验收失败')
    after = backend.metadata()
    before = operation['before']['metadata']
    if selected['release']['schema_version'] == 2:
        if plan is None:
            asset = selected['release']['migrations']['plan']
            raw = safe_read(backend.root / 'releases' / selected['release']['release'] / asset['name'])
            if len(raw) != asset['size'] or hashlib.sha256(raw).hexdigest() != asset['sha256']:
                raise ValueError('槽位健康验收的迁移计划摘要不符')
            plan = validate_migration_plan(strict_json(raw), selected['release'])
        for name, filename in (('bench', 'db.sqlite'), ('gateway', 'gateway.sqlite')):
            try:
                with closing(sqlite3.connect(
                    'file:' + quote(str(backend.data / name / filename), safe='/') + '?mode=ro',
                    uri=True,
                    timeout=5.0,
                )) as connection:
                    rows = connection.execute(
                        'SELECT migration_id,version,checksum FROM system_schema_migrations ORDER BY version'
                    ).fetchall()
            except sqlite3.Error as error:
                raise ValueError('候选数据库迁移台账未完成') from error
            expected = [(step['id'], step['version'], step['checksum']) for step in plan['databases'][name]['steps']]
            if rows[:len(expected)] != expected:
                raise ValueError('候选数据库台账与受信计划不符')
    if after['identity_sha256'] != before['identity_sha256']:
        raise ValueError('更新改变了受保护账号身份或资源')
    for name in ('bench', 'gateway'):
        if (operation['original']['release']['data_compatibility'][name]['contract']
                == selected['release']['data_compatibility'][name]['contract']
                and before['database_schema'][name] != after['database_schema'][name]):
            raise ValueError('未声明数据迁移改变了数据库结构')
    operation['after'] = {
        'database_schema': after['database_schema'],
        'identity_sha256': after['identity_sha256'],
        'data_contracts': {name: selected['release']['data_compatibility'][name]['contract'] for name in ('bench', 'gateway')},
    }
    same_contract = (
        operation['original']['release']['data_compatibility']['gateway']['contract']
        == selected['release']['data_compatibility']['gateway']['contract']
    )
    if same_contract and after['software'] != before['software']:
        backend.restore_software(before['software'], after['software'])
    statuses = {}
    for role in ('gateway', 'orchestrator'):
        reply = backend.slot_request(slot, role, '/internal/standby/ready', timeout=5.0)
        if reply.get('ready') is not True or reply.get('stage') not in ('serving', 'active'):
            raise ValueError(f'蓝绿槽位 {slot} {role} 尚未进入 serving 就绪态')
        statuses[role] = reply
    return statuses


def online_backup_databases(backend, operation: dict) -> dict:
    """复用既有非冻结 `Connection.backup()` 落盘独立 `operations/<op_id>/online-backup` 目录。

    绝不触碰 `database-snapshot` 目录，也不修改离线恢复快照清单契约。
    :param backend: `HostDeployment` 实例。
    :param operation: 当前更新操作记录。
    :return: 在线热备清单对象。
    """
    folder = backend.root / 'operations' / operation['operation_id'] / 'online-backup'
    # 传入 frozen_sources=None 强制走非冻结 SQLite Connection.backup() 分支，蓝组全程保持在线读写。
    return create_snapshot(backend.data, folder, backend.policy['deployment'], operation, frozen_sources=None)


def drain_retired_slot(
    backend,
    source_slot: str,
    target_slot: str,
    *,
    grace_seconds: float = BLUE_DRAIN_GRACE_SECONDS,
    poll_interval: float = 1.0,
    on_active_accounts=None,
    stop_event: threading.Event | None = None,
) -> dict:
    """后台观测已退居排空的旧槽位，待长连接归零（或达宽限上限）后优雅退场并收敛状态。

    :param backend: `HostDeployment` 实例。
    :param source_slot: 正在排空的旧槽位（`blue` / `green`）。
    :param target_slot: 当前活跃的新槽位。
    :param grace_seconds: 超长连接宽限秒数上限（默认 300s）。
    :param poll_interval: 轮询间隔秒数。
    :param on_active_accounts: 回调当前旧槽仍在途的账号 ID 集合，供滚动更新延后这些账号。
    :param stop_event: 可选提前终止等待事件（测试或进程停机用）。
    :return: 排空收敛结果摘要。
    """
    deadline = time.monotonic() + max(0.0, grace_seconds)
    old_upstream = f'http://gateway-{source_slot}:5674'
    drained_cleanly = False
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                return {'retired': False, 'reason': 'stopped', 'source_slot': source_slot}
            try:
                controls = backend.slot_controls(source_slot, require_both=False)
            except Exception:
                # Docker 临时抖动视为旧槽尚未确认空闲，继续在宽限内重试，避免排空线程异常早退留下孤立旧槽。
                if time.monotonic() >= deadline:
                    break
                if stop_event is not None:
                    stop_event.wait(poll_interval)
                else:
                    time.sleep(poll_interval)
                continue
            if not controls or not any((c.get('State') or {}).get('Running') for c in controls.values()):
                drained_cleanly = True
                break
            active_accounts: set[int] = set()
            gw_busy = False
            gw_container = controls.get('gateway')
            if gw_container and (gw_container.get('State') or {}).get('Running'):
                try:
                    gw_status = backend.slot_request(
                        source_slot, 'gateway', '/admin/runtime/system-update/status', timeout=5.0
                    )
                    sse = int(gw_status.get('sse_active') or 0)
                    ws = int(gw_status.get('ws_active') or 0)
                    active = int(gw_status.get('active') or 0)
                    raw_accounts = gw_status.get('active_accounts') or []
                    active_accounts = {int(x) for x in raw_accounts if isinstance(x, int)}
                    gw_busy = (sse > 0 or ws > 0 or active > 0)
                except Exception:
                    gw_busy = True
            ingress_busy = False
            try:
                ing = backend.ingress_request('/_ingress/status', timeout=5.0)
                bucket = (ing.get('upstreams') or {}).get(old_upstream) or {}
                ingress_busy = any(int(bucket.get(k) or 0) > 0 for k in ('http_active', 'sse_active', 'ws_active'))
            except Exception:
                ingress_busy = False
            if on_active_accounts is not None:
                on_active_accounts(active_accounts)
            if not gw_busy and not ingress_busy:
                drained_cleanly = True
                break
            if time.monotonic() >= deadline:
                break
            if stop_event is not None:
                stop_event.wait(poll_interval)
            else:
                time.sleep(poll_interval)
    finally:
        if on_active_accounts is not None:
            on_active_accounts(set())

    # 销毁前复核持久化槽位归属：若期间旧槽已被重新启用为 active 或不再登记为 draining_slot，严禁误毁。
    current = read_ingress_upstream(backend.gate)
    if current is not None and (
        current.get('active_slot') == source_slot or current.get('draining_slot') != source_slot
    ):
        return {
            'retired': False,
            'reason': 'ownership_changed',
            'drained_cleanly': drained_cleanly,
            'source_slot': source_slot,
            'target_slot': target_slot,
        }

    # 发送优雅 SIGTERM（30s 宽限以便 gateway 刷盘 DiagnosticsStore）后移除旧槽容器。
    backend.destroy_slot(source_slot, graceful_seconds=30)

    # 清除 draining_slot/draining_gateway_url，使绿组后续可正常走崩溃恢复路径。
    current = read_ingress_upstream(backend.gate)
    if current and current.get('active_slot') == target_slot and current.get('draining_slot') == source_slot:
        write_ingress_upstream(
            backend.gate,
            active_slot=target_slot,
            draining_slot=None,
            draining_gateway_url=None,
            activation_epoch=int(current.get('activation_epoch') or 1),
        )
    try:
        active_controls = list(backend.slot_controls(target_slot, require_both=False).values())
        backend.refresh_account_firewall(active_controls)
    except Exception:
        pass
    return {
        'retired': True,
        'drained_cleanly': drained_cleanly,
        'source_slot': source_slot,
        'target_slot': target_slot,
    }
