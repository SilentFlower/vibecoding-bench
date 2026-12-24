"""中央 AGY 归属的传输、节点回执与容量路由。"""
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
import time
import uuid
from urllib.error import HTTPError

from docker.errors import DockerException

from account_isolation import ISOLATION_VERSION, ROLE_COLUMNS
from account_runtime import RuntimeBusy, RuntimeCapacityUnavailable
from account_update_identity import configured_release
from system_update_rollout import remote_node_environment_rollout
from agy_capacity import CapacityError, _receipt as capacity_receipt, change_capacity
from agy_environment import BackgroundPreparationDeferred, INITIAL_PREPARATION, background_wake, lookup, register, stop_environment, summary, transport
from agy_kernel_selection import record_observed_source_version
from agy_node import AgyNode
from agy_node_contract import AgyLocation, AgyPreparation
from cluster_deployment import node_container_name
from cluster_execution import NodeExecution
from cluster_transport import NodeTransport, extract_binding_capabilities


class AgyPlacement:
    """按唯一 AGY 归属路由中央操作。@param service 中央集群服务。@param runtime 中央运行时。"""

    def __init__(self, service, runtime):
        """保存中央权威和本机目标投影。@param service 集群服务。@param runtime 中央运行时。@return 无。"""
        self.service, self.runtime = service, runtime
        self.store = service.store
        self.local = AgyNode(NodeExecution(runtime.data, runtime.host_data, 'local',
            runtime.deployment, service.local_client, local_runtime=runtime))

    def command(self, node_id: int, operation: str, payload: dict) -> dict:
        """经固定节点控制执行原动作。@param node_id 节点。@param operation 固定 AGY 动作。@param payload 原范围。@return 私有回执。"""
        node = self.store.get(node_id)
        if node['kind'] == 'local':
            return self.local.call(operation, payload)
        return self.service.connection(node_id).agy_environment(
            node_container_name(self.runtime.deployment, node['node_key']), payload, operation)

    def configuration(self, account_id: int, operation_id: str | None = None) -> dict:
        """读取原 AGY 网关的最新配置及指定操作证明。@param account_id 网关账号。@param operation_id 容量操作。@return 当前配置。"""
        query = '' if operation_id is None else '?capacity_operation=' + operation_id
        config = self.runtime.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config' + query)
        if (config.get('account_id') != account_id or config.get('platform') != 'antigravity'
                or config.get('auth_type') != 'oauth'):
            raise ValueError('AGY 网关账号身份已变化')
        return config

    def scope(self, row: dict, assignment: dict) -> dict:
        """冻结权威环境及执行来源。@param row 当前环境。@param assignment 当前分配。@return 节点精确定位。"""
        return AgyLocation(node_key=assignment['node_key'], account_id=row['gateway_account_id'],
            environment_id=row['environment_id'], assignment_revision=assignment['revision'],
            generation=row['generation']).model_dump()

    @contextmanager
    def current(self, account_id: int):
        """同一锁内重读 AGY 环境和归属。@param account_id 网关账号。@return 当前环境及归属。"""
        row = lookup(self.runtime, account_id)
        if row is None:
            raise ValueError('AGY 账号运行环境尚未登记')
        with self.runtime.environment_lock(row['environment_id']):
            updated = lookup(self.runtime, account_id)
            if updated is None or updated['environment_id'] != row['environment_id']:
                raise ValueError('AGY 网关环境已变化')
            yield updated, self.store.agy_assignment(account_id)

    def transport(self, account_id: int, *, wake: bool, background: bool = False) -> dict | None:
        """解析当前执行节点并核对真实绑定。@param account_id 网关账号。@param wake 业务是否唤醒。@param background 是否为后台准备。@return 受限绑定。"""
        if lookup(self.runtime, account_id) is None:
            if not wake:
                return None
            config = self.configuration(account_id)
            if config.get('status') != 'active' or config.get('credential_state', {}).get('phase') != 'ready':
                raise ValueError('AGY 网关凭据或账号尚未就绪')
            register(self.runtime, account_id)
        with self.current(account_id) as (row, assignment):
            if 'agy_account_deletion' in json.loads(row['fingerprint_json']):
                raise ValueError('AGY 原账号正在删除')
            if background:
                if assignment['phase'] != 'ready':
                    raise BackgroundPreparationDeferred('node_transition')
                if not assignment['enabled']:
                    raise BackgroundPreparationDeferred('node_paused')
                configuration = self.configuration(account_id)
                wake = background_wake(row, configuration)
            if not self._accepts(assignment):
                raise ValueError('AGY 所属节点正在维护或已暂停接单')
            if assignment['kind'] == 'local':
                return transport(self.runtime, account_id, wake=wake, allow_eviction=not background)
            node = self.store.get(assignment['node_id'])
            prepared = json.loads(node['preparation_json'] or '{}')
            admitted = prepared.get('state') == 'prepared' and prepared.get('release') == self.runtime.release_id
            service = getattr(self, 'service', None)
            if not admitted and service is not None and hasattr(service, 'node_account_admitted'):
                admitted = service.node_account_admitted(
                    node,
                    kind='agy',
                    account_id=account_id,
                    environment_id=row['environment_id'],
                    target_release=self.runtime.release_id,
                )
            if not admitted:
                raise ValueError('AGY 所属节点需要准备同批运行组件')
            remote_rollout = remote_node_environment_rollout(self.runtime, node['node_key'], row['environment_id'])
            allowed_prev_release = (
                remote_rollout.get('release_id')
                if isinstance(remote_rollout, dict)
                and remote_rollout.get('kind') == 'agy'
                and remote_rollout.get('gateway_account_id') == account_id
                and remote_rollout.get('generation') == row['generation']
                else None
            )
            # node-control 热换窗（switching_control）或跨版本预热放行期间，仅对处于 ready 态的环境
            # 复用已核验运行绑定，避免不必要触发 agy-prepare 且绝不将请求发往已停机发送器。
            if (not background and row.get('state') == 'ready'
                    and service is not None and hasattr(service.transports, 'existing_agy')
                    and (prepared.get('phase') == 'switching_control' or allowed_prev_release is not None)):
                existing = service.transports.existing_agy(
                    node['node_key'], row['environment_id'], assignment['revision'], row['generation'], account_id
                )
                target_account_release = configured_release(self.runtime)
                if existing is not None and (
                    existing.release_id == target_account_release
                    or (allowed_prev_release is not None and existing.release_id == allowed_prev_release)
                ):
                    deployment = hashlib.sha256(self.runtime.deployment.encode()).hexdigest()[:12]
                    base = os.environ.get('V3_RUNTIME_URL', 'http://orchestrator:8000').rstrip('/')
                    endpoint = f"{base}/cluster-transports/v2/{deployment}/{node['node_key']}/{row['environment_id']}/{assignment['revision']}"
                    # 复用已核验通道时必须连同 agy_request_backend 与 V2 协议能力位原样回传，
                    # 避免热换窗或远端滚动放行期内网关误判为非 V2 通道并拒绝续轮。
                    return existing.project_binding(endpoint, account_id=account_id)
            # 冷请求恰逢 node-control 热换窗时执行有界短等（≤5s），待新控制容器就绪再调用 agy-prepare。
            if not background and prepared.get('phase') == 'switching_control':
                wait_until = time.monotonic() + 5.0
                while time.monotonic() < wait_until:
                    time.sleep(0.25)
                    node = self.store.get(assignment['node_id'])
                    prepared = json.loads(node['preparation_json'] or '{}')
                    if prepared.get('phase') != 'switching_control':
                        break
            scope = self.scope(row, assignment)
            peer = self.command(assignment['node_id'], 'agy-prepare', AgyPreparation(
                **scope, environment=row, configuration=configuration if background else self.configuration(account_id),
                wake=wake).model_dump(exclude_none=True))
            if background and wake and peer.get('preparation_reason') == 'waiting_capacity':
                self.prepared(peer, scope, wake=False, allowed_previous_release=allowed_prev_release)
                raise RuntimeCapacityUnavailable('AGY 所属节点没有空余环境容量')
            actual, binding = self.prepared(peer, scope, wake=wake, allowed_previous_release=allowed_prev_release)
            self._mirror(row, assignment, actual)
            if binding is None:
                return None
            address = str(ipaddress.ip_address(peer['sender_address']))
            path = self.service.connection(assignment['node_id']).sender_socket(row['environment_id'], address)
            self.service.transports.register(NodeTransport(node['id'], node['node_key'], account_id,
                row['environment_id'], assignment['revision'], actual['generation'], path, binding['secret'],
                agy=True, gateway_account_id=account_id, release_id=binding['release_id'],
                binding_capabilities=extract_binding_capabilities(binding)))
            deployment = hashlib.sha256(self.runtime.deployment.encode()).hexdigest()[:12]
            base = os.environ.get('V3_RUNTIME_URL', 'http://orchestrator:8000').rstrip('/')
            endpoint = f"{base}/cluster-transports/v2/{deployment}/{node['node_key']}/{row['environment_id']}/{assignment['revision']}"
            return {**binding, 'endpoint': endpoint}

    def _accepts(self, assignment):
        if assignment['phase'] == 'ready':
            return assignment['enabled']
        # 排空时网关门禁拦截新请求，已取得原许可的请求及其工具仍可使用出处绑定。
        return self.store.agy_draining(assignment['account_id'], assignment['revision'])

    def prepared(self, peer: dict, scope: dict, *, wake: bool, expected_release: str | None = None,
                 allowed_previous_release: str | None = None) -> tuple[dict, dict | None]:
        """核对节点的精确运行回执。@param peer 节点原回执。@param scope 原节点范围。@param wake 是否已准备。@param expected_release 可选目标账号批次。@param allowed_previous_release 预热/滚动放行允许的旧账号批次。@return 实际环境和绑定。"""
        actual, binding = peer.get('environment'), peer.get('binding')
        if (peer.get('protocol') != 1 or peer.get('node_key') != scope['node_key']
                or peer.get('assignment_revision') != scope['assignment_revision']
                or not isinstance(actual, dict) or actual.get('gateway_account_id') != scope['account_id']
                or actual.get('platform') != 'antigravity' or actual.get('account_id') is not None
                or actual.get('environment_id') != scope['environment_id']
                or actual.get('name') != f"agy:{scope['account_id']}"
                or type(actual.get('generation')) is not int or actual['generation'] < scope['generation']
                or actual.get('state') not in ('ready', 'stopped')
                or actual.get('isolation_version') != ISOLATION_VERSION):
            raise ValueError('AGY 实际环境回执归属已变化')
        if binding is not None:
            expected_rel = expected_release or configured_release(self.runtime)
            release_ok = (
                binding.get('release_id') == expected_rel
                or (allowed_previous_release is not None and binding.get('release_id') == allowed_previous_release)
            )
            if (not isinstance(binding, dict) or binding.get('account_id') != scope['account_id']
                    or binding.get('environment_id') != scope['environment_id']
                    or binding.get('generation') != actual['generation']
                    or not release_ok
                    or not isinstance(binding.get('secret'), str) or not 32 <= len(binding['secret']) <= 256
                    or not all(isinstance(actual.get(field), str) for field in ROLE_COLUMNS.values())):
                raise ValueError('AGY 实际发送绑定或角色回执无效')
            ipaddress.ip_address(peer['sender_address'])
        elif wake:
            raise ValueError('AGY 实际发送器尚未准备')
        return actual, binding

    def _mirror(self, row, assignment, actual):
        before, after = json.loads(row['fingerprint_json']), json.loads(actual['fingerprint_json'])
        if any(before.get(key) != after.get(key) for key in ('hostname', 'machine_id', 'mac', 'tz', 'lang')):
            raise ValueError('AGY 逻辑环境身份已变化')
        current = self.store.agy_assignment(row['gateway_account_id'])
        if any(current[key] != assignment[key] for key in ('node_id', 'revision', 'phase')):
            raise ValueError('AGY 环境准备期间节点归属已变化')
        if 'agy_account_deletion' in before:
            # 节点镜像只返回运行指纹，中央删除意图直到账号提交和归档都必须可恢复。
            after['agy_account_deletion'] = before['agy_account_deletion']
            actual = {**actual, 'fingerprint_json':json.dumps(after)}
        self.runtime._update(row, **{key: actual[key] for key in (
            'fingerprint_json', 'generation', 'state', 'isolation_version', *ROLE_COLUMNS.values())})

    def exact(self, row: dict, assignment: dict, operation: str, **body) -> dict:
        """调用指定代次并核对完整回执。@param row 原环境。@param assignment 原分配。@param operation 固定动作。@return 实际节点回执。"""
        scope = self.scope(row, assignment)
        result = self.command(assignment['node_id'], operation, {**scope, **body})
        if any(result.get(key) != value for key, value in {'protocol': 1, **scope}.items()):
            raise ValueError('AGY 节点返回了过期或其他环境回执')
        return result

    def control(self, row: dict, action: str, body: dict | None = None) -> tuple[bool, object]:
        """管理操作只找当前所属节点。@param row AGY 环境。@param action 固定动作。@param body 原管理入参。@return 是否远程处理及实际结果。"""
        account_id = row['gateway_account_id']
        with self.current(account_id) as (current, assignment):
            if current['generation'] != row['generation'] or assignment['phase'] != 'ready':
                raise ValueError('AGY 环境归属或维护状态已变化')
            if assignment['kind'] == 'local':
                return False, None
            mutating_cache = action in ('kernel-set', 'kernel-apply', 'stop', 'rebuild', 'reconcile', 'quiesce')
            dispatched = False
            try:
                if action in ('stop', 'rebuild', 'reconcile', 'quiesce'):
                    with self._maintenance(account_id, body if action == 'quiesce' else None):
                        dispatched = True
                        result = self.exact(current, assignment, 'agy-control', action=action, body=body or {})
                else:
                    dispatched = mutating_cache
                    result = self.exact(current, assignment, 'agy-control', action=action, body=body or {})
            except Exception:
                # 远端变更已派发但回执或租约释放通信异常时，失效快路径复用缓存防止复用旧能力或已停发送器，
                # 同时保留中继授权避免误杀仍在运行的原热工具轮。
                if dispatched and mutating_cache:
                    service = getattr(self, 'service', None)
                    transports = getattr(service, 'transports', None)
                    if transports is not None and hasattr(transports, 'mark_stale'):
                        transports.mark_stale(assignment['node_key'], current['environment_id'], assignment['revision'])
                raise
            actual = result['environment']
            if (actual.get('platform'), actual.get('gateway_account_id'), actual.get('account_id'),
                    actual.get('environment_id'), actual.get('generation')) != (
                    'antigravity', account_id, None, current['environment_id'], current['generation']):
                raise ValueError('AGY 管理结果与当前环境不一致')
            self._mirror(current, assignment, actual)
            # 换核仅失效快路径能力缓存（保留中继授权供双监督器免排空在途热工具轮回填）；
            # 已确认停机/重建/静默后则直接摘除该环境绑定登记。
            if mutating_cache:
                service = getattr(self, 'service', None)
                transports = getattr(service, 'transports', None)
                if transports is not None:
                    if action in ('kernel-set', 'kernel-apply'):
                        if hasattr(transports, 'mark_stale'):
                            transports.mark_stale(assignment['node_key'], current['environment_id'], assignment['revision'])
                    elif hasattr(transports, 'drop'):
                        transports.drop(assignment['node_key'], current['environment_id'], assignment['revision'])
            value = result['value']
            if action in ('kernel-read', 'kernel-set', 'kernel-apply') and isinstance(value, dict):
                # kernel-apply 的真实返回把目录嵌在 value['catalog']，kernel-read/kernel-set 直接返回目录对象。
                catalog = value.get('catalog') if action == 'kernel-apply' else value
                observed_current = catalog.get('current') if isinstance(catalog, dict) else None
                if isinstance(observed_current, dict):
                    record_observed_source_version(self.runtime, current, observed_current.get('source_version'))
            return True, value

    @contextmanager
    def _maintenance(self, account_id, proof):
        gateway = self.runtime.gateway
        path = f'/admin/runtime/accounts/{account_id}/lease'
        if proof is not None:
            snapshot = gateway._request('GET', path)
            lease = snapshot.get('lease')
            # 网关配置事务持有排他门禁，在活动已经为零时直接调用静默接口。
            if (not lease or lease.get('exclusive') is not True or lease.get('phase') not in ('draining', 'claimed')
                    or lease['owner'] != proof.get('owner') or lease['generation'] != proof.get('generation')
                    or snapshot.get('active') != 0):
                raise ValueError('AGY 配置许可已变化')
            yield
            return
        owner = 'maintenance:' + uuid.uuid4().hex
        snapshot = gateway._request('POST', path, {'operation': 'prepare', 'owner': owner})
        lease = snapshot.get('lease')
        if not lease or lease.get('owner') != owner or lease.get('exclusive') is not True:
            raise RuntimeBusy('AGY 维护许可未确认')
        proof = {'owner': owner, 'generation': lease['generation']}
        try:
            if snapshot.get('active') != 0 or snapshot.get('waiting'):
                raise RuntimeBusy('AGY 账号仍有原请求或工具工作')
            claimed = gateway._request('POST', path, {'operation': 'claim', **proof})
            if (claimed.get('lease') or {}).get('phase') != 'claimed':
                raise RuntimeBusy('AGY 维护许可尚未认领')
            yield
        finally:
            gateway._request('POST', path, {'operation': 'release', **proof})

    def summary(self, row: dict) -> dict:
        """按归属读取环境的实际公开状态。@param row 中央环境。@return 环境卡片投影。"""
        assignment = self.store.agy_assignment(row['gateway_account_id'])
        if assignment['kind'] == 'local':
            return {**summary(self.runtime, row), 'node': assignment}
        observed = {'fingerprint': json.loads(row['fingerprint_json']), 'state': 'node_unreachable',
            'role_status': {role: 'unknown' for role in ROLE_COLUMNS}, 'busy': True, 'request_backend': 'agy159',
            'node_observed': False, 'node_message': 'AGY 所属节点状态待核对', 'platform_release': self.runtime.release_id}
        observed['fingerprint'].pop(INITIAL_PREPARATION, None)
        try:
            value = self.exact(row, assignment, 'agy-inspect')['environment']
            observed.update(value, node_observed=True, node_message='已读取 AGY 所属节点的实际环境')
            effective = value.get('agy_effective_kernel') if isinstance(value, dict) else None
            if isinstance(effective, dict):
                record_observed_source_version(self.runtime, row, effective.get('source_version'))
        except (ValueError, RuntimeError, OSError, DockerException, KeyError, TypeError):
            pass
        return {**{key: value for key, value in row.items() if key != 'fingerprint_json'},
            **observed, 'node': assignment}

    def capacity(self, account_id: int, operation_id: str, before: int, target: int, phase: str) -> None:
        """在原代次完成网关容量协议。@param account_id 网关账号。@param operation_id 容量操作。@param before 原容量。@param target 新容量。@param phase 原阶段。@return 无。"""
        if lookup(self.runtime, account_id) is None:
            change_capacity(self.runtime, account_id, operation_id, before, target, phase)
            return
        with self.current(account_id) as (row, assignment):
            if assignment['phase'] != 'ready':
                if phase == 'prepare':
                    raise CapacityError('capacity_changed')
                if phase == 'settle' and not self.store.agy_draining(account_id, assignment['revision']):
                    return
            self._change_capacity(row, assignment, operation_id, before, target, phase)

    def _change_capacity(self, row, assignment, operation_id, before, target, phase):
        account_id = row['gateway_account_id']
        receipt = self._capacity_receipt(row, assignment)
        # 新归属只接受自己已有的操作回执，原归属的迟到 settle 不能改写新代次。
        if phase == 'settle' and not (receipt and receipt['operation_id'] == operation_id):
            return
        if assignment['kind'] == 'local':
            change_capacity(self.runtime, account_id, operation_id, before, target, phase)
            return
        authorities = {operation_id: self.configuration(account_id, operation_id)}
        if receipt and receipt['operation_id'] not in authorities:
            previous = receipt['operation_id']
            authorities[previous] = self.configuration(account_id, previous)
        value = self.exact(row, assignment, 'agy-capacity', operation_id=operation_id,
            before=before, target=target, phase=phase, authorities=authorities)
        if value.get('error') in ('capacity_changed', 'capacity_memory', 'capacity_pending'):
            raise CapacityError(value['error'])
        if value.get('operation_id') != operation_id:
            raise ValueError('AGY 容量回执不属于原操作')

    def _capacity_receipt(self, row, assignment):
        if assignment['kind'] == 'local':
            return capacity_receipt(self.runtime, row)
        return self.exact(row, assignment, 'agy-capacity-state')['receipt']

    def settle_capacity(self, row: dict, assignment: dict) -> None:
        """迁移前核对并收口原归属容量。@param row 源环境。@param assignment 源分配。@return 无。"""
        receipt = self._capacity_receipt(row, assignment)
        if receipt:
            self._change_capacity(row, assignment, receipt['operation_id'], receipt['before'], receipt['target'], 'reconcile')
        if self._capacity_receipt(row, assignment) is not None:
            raise CapacityError('capacity_pending')

    def reconcile_capacities(self) -> None:
        """按当前 SSH 归属收口已丢失响应的容量调整。@return 无。"""
        for assignment in self.store.agy_assignments():
            if assignment['kind'] != 'ssh' or assignment['phase'] != 'ready':
                continue
            try:
                with self.current(assignment['account_id']) as (row, current):
                    if current == assignment:
                        self.settle_capacity(row, current)
            except (ValueError, RuntimeError, OSError, DockerException):
                # 活动缩容或暂时失联保留原回执，后续周期继续核对。
                continue

    def prepare_deletion(self, account_id: int, proof: dict) -> None:
        """在原许可内记录删除目标，然后清空所属节点。@param account_id 网关账号。@param proof 网关租约与可选的重试环境。@return 无。"""
        expected = proof.get('environment_id')
        if lookup(self.runtime, account_id) is None:
            if expected is not None:
                raise ValueError('原 AGY 删除环境已经变化')
            return
        with self.current(account_id) as (row, assignment):
            scope = self.scope(row, assignment)
            fingerprint = json.loads(row['fingerprint_json'])
            intent = fingerprint.get('agy_account_deletion')
            if (assignment['phase'] != 'ready' or expected is not None and (expected != row['environment_id'] or intent is None)
                    or intent is not None and intent != scope):
                raise ValueError('原 AGY 删除范围已经变化')
            with self._maintenance(account_id, proof):
                if intent is None:
                    fingerprint['agy_account_deletion'] = scope
                    self.runtime._update(row, fingerprint_json=json.dumps(fingerprint))
                if not self._removed(row, scope):
                    self._remove_deletion_roles(row, assignment)
                    fingerprint = json.loads(row['fingerprint_json'])
                    fingerprint['agy_removed_generation'] = row['generation']
                    self.runtime._update(row, fingerprint_json=json.dumps(fingerprint))

    @staticmethod
    def _removed(row, scope):
        fingerprint = json.loads(row['fingerprint_json'])
        return (fingerprint.get('agy_account_deletion') == scope
            and fingerprint.get('agy_removed_generation') == row['generation']
            and row['state'] == 'stopped' and not any(row.get(column) for column in ROLE_COLUMNS.values()))

    def _remove_deletion_roles(self, row, assignment):
        if assignment['kind'] == 'local':
            if self.runtime._running_sender_active(row):
                raise ValueError('AGY 原发送器仍有活动，等待删除重试')
            stop_environment(self.runtime, row, remove=True)
            self.runtime.remove_retired_work_files(row)
            return
        actual = self.exact(row, assignment, 'agy-control', action='retire', body={})['environment']
        if (any(actual.get(k) != row[k] for k in ('gateway_account_id','platform','environment_id','generation','account_id'))
                or actual.get('state') != 'stopped' or any(actual[k] is not None for k in ROLE_COLUMNS.values())):
            raise ValueError('AGY 删除回执与原环境或角色移除结果不一致')
        self._mirror(row, assignment, actual)

    def finish_deletion(self, account_id: int, *, visible: set[int] | None = None) -> bool:
        """核实已删除账号的原环境并归档，重试沿同一持久归属。@param account_id 网关账号。@param visible 本轮完整账号列表。@return 是否存在并已归档。"""
        if lookup(self.runtime, account_id) is None:
            return False
        with self.current(account_id) as (row, assignment):
            intent = json.loads(row['fingerprint_json']).get('agy_account_deletion')
            if intent is not None and intent != self.scope(row, assignment):
                raise ValueError('原删除回执的节点或代次已变化')
            if assignment['phase'] == 'retired':
                return True
            if assignment['phase'] != 'ready':
                raise ValueError('AGY 环境归属正在变更，请重试原删除')
            if visible is None:
                visible = {item['id'] for item in self.runtime.gateway.list_accounts(require_complete=True, platform='antigravity')}
            if account_id in visible:
                return False
            try:
                self.configuration(account_id)
            except ValueError as error:
                cause = error.__cause__
                if not isinstance(cause, HTTPError) or cause.code != 404:
                    raise
            else:
                return False
            # 凭据副本清理也需要原代回执，只有停止状态的旧记录仍需到所属节点核验。
            if not self._removed(row, self.scope(row, assignment)):
                self._remove_deletion_roles(row, assignment)
            candidate = {**assignment, 'environment_id': row['environment_id'], 'generation': row['generation']}
            if not self.store.retire_agy_assignment(candidate):
                raise ValueError('AGY 环境清理回执已变化，请重试原删除')
            return True

    def reconcile_retired(self) -> None:
        """恢复网关提交后中断的删除，节点暂时失联时保留原归属。@return 无。"""
        candidates = self.store.agy_retirement_candidates()
        if not candidates:
            return
        visible = {row['id'] for row in self.runtime.gateway.list_accounts(require_complete=True, platform='antigravity')}
        for candidate in candidates:
            account_id = candidate['account_id']
            try:
                if account_id not in visible:
                    self.finish_deletion(account_id, visible=visible)
                elif candidate.get('pending'):
                    # 回调网关时不持环境锁，网关重新取得维护许可并核对原环境。
                    self.runtime.gateway._request('DELETE', f"/admin/accounts/{account_id}?environment_id={candidate['environment_id']}")
            except (ValueError, RuntimeError, OSError, DockerException):
                continue
