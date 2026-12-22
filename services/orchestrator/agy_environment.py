"""把网关AGY账号接入现有隔离角色和环境生命周期。"""
import json
import hashlib
import logging
import re
import shutil
import os
import stat
import time
import uuid
from contextlib import nullcontext
from urllib.parse import unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from docker.errors import NotFound

from account_isolation import ISOLATION_VERSION, ROLE_COLUMNS, create_environment, role_container
from account_runtime import RuntimeBusy
from account_update_identity import compatible_account_origin, configured_release, role_release
from agy_auth import CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_LABEL, CANDIDATE_SHA256, CANDIDATE_VERSION, TUI_BACKEND
from agy_cli_logs import archive as archive_cli_logs
from agy_kernel import IDENTIFIER, NATIVE_SOURCES, candidate_receipt, configured_paths, effective_kernel, kernel_id, request_kernel, selection, supports_tool_continuation
from native_capture_policy import capture_enabled
from native_criu_settings import read_settings as read_criu
from resource_budget import account_limits, agy_worker_limits, default_account_memory
from runtime_files import atomic_json
from runtime_names import account_container_prefix
from system_update_gate import UPDATE_GATE, update_open

INITIAL_PREPARATION = 'agy_initial_preparation_pending'


class BackgroundPreparationDeferred(ValueError):
    """等待当前账号、环境或节点重新具备后台准备资格。"""


def sender_config(configuration: dict, fingerprint: dict, labels: dict, *, allow_transitional_1520: bool = False) -> dict:
    """核对现役镜像并冻结 AGY 资源。
    @param configuration 网关配置。
    @param fingerprint 账号预算。
    @param labels 目标镜像。
    @param allow_transitional_1520 仅滚动升级授权的运行中旧镜像容器允许校验过渡 1.5.20 标签。
    @return 发送器容量。
    """
    required_label = CANDIDATE_LABEL if allow_transitional_1520 else CANDIDATE_161_LABEL
    if (labels.get('vibebench.agy-runtime-protocol') != '1'
            or TUI_BACKEND not in (labels.get(required_label) or '').split(',')):
        raise ValueError('账号镜像缺少固定 AGY 1.6.1 运行能力')
    workers = configuration.get('concurrency')
    sender_mib, _ = agy_worker_limits(workers, fingerprint)
    return {'max_workers': workers, 'memory_mib': sender_mib}


def lookup(runtime, gateway_id: int) -> dict | None:
    """只读查询网关账号的独立API环境。@param runtime 现有运行时。@param gateway_id 网关ID。@return 环境或空。"""
    connection = runtime.database()
    try:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='platform_api_environments'").fetchone():
            return None
        row = connection.execute("SELECT e.*,p.gateway_account_id,p.platform FROM platform_api_environments p "
            "JOIN account_environments e ON e.environment_id=p.environment_id WHERE p.gateway_account_id=?", (gateway_id,)).fetchone()
        if row and row['account_id'] is not None:
            raise ValueError('AGY API环境被错误绑定到工程账号')
        return dict(row) if row else None
    finally:
        connection.close()


def lookup_environment(runtime, environment_id: str) -> dict | None:
    """按实际环境ID读取平台归属。@param runtime 现有运行时。@param environment_id 环境。@return AGY环境或空。"""
    connection=runtime.database()
    try:
        # 旧环境测试夹具只建立冻结基线；生产由增量迁移建立映射表。
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='platform_api_environments'").fetchone():
            return None
        row=connection.execute("SELECT e.*,p.gateway_account_id,p.platform FROM account_environments e JOIN platform_api_environments p "
            "ON e.environment_id=p.environment_id WHERE e.environment_id=?",(environment_id,)).fetchone()
        return dict(row) if row else None
    finally:
        connection.close()


def capture(runtime, row: dict, change: dict | None = None) -> dict:
    """复用现有采集开关，CAS核对账号和环境代次。@param runtime 运行时。@param row 原环境。@param change 显式变更。@return 公开状态。"""
    fingerprint=json.loads(row['fingerprint_json'])
    enabled=capture_enabled(fingerprint)
    revision=hashlib.sha256(json.dumps([row['environment_id'],row['gateway_account_id'],enabled]).encode()).hexdigest()
    if change is not None:
        if change.get('expected_generation')!=row['generation'] or change.get('expected_revision')!=revision or type(change.get('enabled')) is not bool:
            raise ValueError('环境或采集配置已变化，请重新读取')
        enabled=change['enabled']
        fingerprint['native_capture_enabled']=enabled
        configuration=runtime.read_sender_configuration(row)
        configuration['native_capture_dir']='/flows/api/agy-prepared' if enabled else None
        runtime._write_sender_config(row,configuration)
        runtime._update(row,fingerprint_json=json.dumps(fingerprint))
        return capture(runtime,row)
    applied=None
    try:
        applied=bool(runtime.read_sender_configuration(row).get('native_capture_dir'))==enabled
    except OSError:
        pass
    return {'enabled':enabled,'generation':row['generation'],'revision':revision,'applied':applied,
        'supported':True,'tls_observer':{'state':'unavailable','reason':'agy_native_frames'}}


def summary(runtime, row: dict) -> dict:
    """复用环境卡片并只读实际发送器观测。@param runtime 现有运行时。@param row AGY归属环境。@return 脱敏环境投影。"""
    result=dict(row)
    result['fingerprint']=json.loads(result.pop('fingerprint_json'))
    initial_preparation = result['fingerprint'].pop(INITIAL_PREPARATION, False) is True
    connection = runtime.database()
    try:
        # 网关账号 ID 与任务账号 ID 各自独立。AGY 的执行归属取固定本机节点。
        local = connection.execute("SELECT id AS node_id,node_key,name AS node_name,kind,enabled FROM cluster_nodes "
            "WHERE node_key='local' AND kind='local' AND deleted_at IS NULL").fetchone()
    finally:
        connection.close()
    if local is not None:
        result['node'] = {**dict(local), 'enabled': bool(local['enabled'])}
        result['node_message'] = '反重力 API 在本机执行'
    result.update(role_status=runtime.role_status(row),request_backend='agy159',run_window=None,
        can_reprofile=False,reprofile_message='AGY环境按网关账号管理',identity_status='AGY账号独立OAuth HOME',
        native_preparation=None,native_kernel=None,native_kernels=None,cli_versions=[],criu=None,
        platform_release=runtime.release_id,content_capture=capture(runtime,row),busy=False)
    state = 'unprepared' if initial_preparation else 'sleeping' if row['state'] == 'stopped' else 'unknown'
    result['agy_runtime']={'state':state}
    result['agy_effective_kernel'] = effective_kernel(runtime, row)
    criu_observation = None
    if result['role_status'].get('sender')=='running':
        try:
            configuration=runtime.read_sender_configuration(row)
            binding=configuration['binding']
            request=Request(binding['endpoint']+'/internal/status',headers={'Authorization':'Bearer '+binding['secret']})
            with build_opener(ProxyHandler({})).open(request,timeout=3) as response:
                value=json.loads(response.read(1048577))
            if value.get('environment_id')!=row['environment_id'] or value.get('generation')!=row['generation']:
                raise ValueError('AGY观测代次不一致')
            result['busy']=value['active']>0
            if isinstance(value.get('agy'),dict):
                observed = dict(value['agy'])
                criu_observation = {'environment_id':row['environment_id'],'generation':row['generation'],
                    'module_root':observed.get('module_root'),'restore':observed.pop('restore',None),
                    'checked_at_ms':time.time_ns()//1_000_000}
                loaded = observed.pop('module_root', None)
                observed.pop('idle_identity', None)
                result['agy_runtime'].update(observed)
                if loaded is not None:
                    result['agy_runtime']['loaded_kernel'] = kernel_id(loaded)
                    agy = configuration.get('agy') or {}
                    source = observed.get('source_sha256')
                    if source is None and loaded == agy.get('module_root'):
                        source = agy.get('source_sha256')
                    if isinstance(source, str) and source in NATIVE_SOURCES:
                        result['agy_runtime'].update(version=NATIVE_SOURCES[source][0], source_sha256=source)
                if value['agy'].get('state') in ('unknown','reconcile'):
                    result['state']='reconcile'
                    result['reconcile_allowed']=True
        except (ValueError,OSError):
            result['agy_runtime']['state']='unknown'
    if row.get(ROLE_COLUMNS['sender']):
        try:
            criu = read_criu(runtime,row,criu_observation)
            if criu['installed']:
                result['criu'] = criu
        except (ValueError,OSError,NotFound):
            pass
    return result


def register(runtime, gateway_id: int) -> dict:
    """在单事务中登记独立归属，保留工程账号命名空间。@param runtime 现有运行时。@param gateway_id 网关ID。@return 持久环境。"""
    if type(gateway_id) is not int or gateway_id < 1:
        raise ValueError('AGY网关账号ID无效')
    with runtime.lock:
        row = lookup(runtime, gateway_id)
        if row:
            return row
        fingerprint = runtime.fingerprint(None)
        fingerprint.update(mem=default_account_memory(), swap=os.environ.get('V3_ACCOUNT_SWAP', '0'))
        fingerprint[INITIAL_PREPARATION] = True
        account_limits(fingerprint['mem'], fingerprint['swap'])
        connection = runtime.database()
        try:
            with connection:
                environment_id = uuid.uuid4().hex
                # 冒号不属于工程账号合法字符，避免跨平台同名环境复用。
                connection.execute("INSERT INTO account_environments(environment_id,name,fingerprint_json,isolation_version) VALUES(?,?,?,?)",
                    (environment_id, 'agy:'+str(gateway_id), json.dumps(fingerprint), ISOLATION_VERSION))
                connection.execute("INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) VALUES(?,?,?)",
                    (gateway_id, environment_id, 'antigravity'))
        finally:
            connection.close()
        return lookup(runtime, gateway_id)


def _apply_initial_preset(runtime, row: dict, config: dict) -> None:
    """在账号首次启动前按网关声明的初始内核预设准备并原子落盘 agy-kernel-startup.json。
    调用方必须持有 runtime.environment_lock(row['environment_id'])。
    @param runtime 账号运行时。
    @param row 当前账号环境记录。
    @param config 网关账号运行配置。
    @return 无。
    """
    if (config.get('initial_kernel_preset') != '1.6.1-v2'
            or row.get('generation') != 0
            or row.get('sender_container_id')):
        return
    if selection(runtime, row) is not None:
        return
    from agy_kernel import module_root, prepare_preset
    from agy_kernel_release import PRESET_KERNELS

    prepare_preset(runtime, row, '1.6.1-v2')
    atomic_json(runtime._root(row) / 'runtime/agy-kernel-startup.json', {
        'account_id': row['gateway_account_id'],
        'generation': row['generation'],
        'release': configured_release(runtime),
        'module_root': module_root(PRESET_KERNELS['1.6.1-v2']),
    })


def register_ready(runtime, gateway_id: int) -> dict:
    """默认登记已保存且凭据就绪的 AGY 账号。@param runtime 现有编排器。@param gateway_id 网关账号。@return 唯一环境。"""
    config = runtime.gateway._request('GET', f'/admin/runtime/accounts/{gateway_id}/config')
    if (config.get('account_id') != gateway_id or config.get('platform') != 'antigravity' or config.get('auth_type') != 'oauth'
            or config.get('credential_state', {}).get('phase') != 'ready'):
        raise ValueError('AGY 账号凭据尚未就绪')
    row = register(runtime, gateway_id)
    with runtime.environment_lock(row['environment_id']):
        current = lookup(runtime, gateway_id)
        if current is not None and current['environment_id'] == row['environment_id']:
            _apply_initial_preset(runtime, current, config)
            return current
    return row


def background_wake(row: dict, config: dict) -> bool:
    """按原环境及网关门禁判定后台绑定用途。@param row 已锁定环境。@param config 当前账号配置。@return 首启为真，运行中为假。"""
    if (config.get('status') != 'active' or config.get('api_accepting') is not True
            or config.get('work_enabled') is not True):
        raise BackgroundPreparationDeferred('account_disabled')
    if config.get('credential_state', {}).get('phase') != 'ready':
        raise BackgroundPreparationDeferred('credentials_not_ready')
    if row['state'] == 'ready':
        return False
    if (row['state'] == 'stopped' and row['generation'] == 0
            and json.loads(row['fingerprint_json']).get(INITIAL_PREPARATION) is True):
        return True
    raise BackgroundPreparationDeferred('environment_stopped' if row['state'] == 'stopped' else 'environment_unavailable')


def _complete_initial_preparation(runtime, row: dict, state: str) -> None:
    fingerprint = json.loads(row['fingerprint_json'])
    if fingerprint.pop(INITIAL_PREPARATION, None) is not None:
        runtime._update(row, state=state, fingerprint_json=json.dumps(fingerprint))
    else:
        runtime._update(row, state=state)


def account_input(configuration: dict, row: dict) -> dict:
    """构造隔离网络的真实网关归属输入。@param configuration 权威配置。@param row API环境。@return 角色创建材料。"""
    proxy = urlsplit(configuration.get('proxy_url') or '')
    if proxy.scheme not in ('http', 'socks5', 'socks5h') or not proxy.hostname or proxy.path not in ('','/') or proxy.query or proxy.fragment:
        raise ValueError('AGY环境需要明确的上游代理')
    return {'name':row['name'], 'cc2api_account_id':configuration['account_id'], 'platform':'antigravity',
        'upstream_proxy_scheme':proxy.scheme, 'upstream_socks5_host':proxy.hostname,
        'upstream_socks5_port':proxy.port or (80 if proxy.scheme=='http' else 1080),
        'upstream_socks5_user':unquote(proxy.username or ''), 'upstream_socks5_pass':unquote(proxy.password or '')}


def transport(runtime, gateway_id: int, *, wake: bool = True, system_maintenance: bool = False,
              capacity_reserved: bool = False, allow_eviction: bool = True, selected_kernel: str | None = None,
              import_preparation: bool = False) -> dict | None:
    """准备 AGY 角色并返回绑定。

    @param runtime 所属节点运行时。
    @param gateway_id 网关账号。
    @param wake 是否唤醒。
    @param system_maintenance 受证系统维护。
    @param capacity_reserved 已保留容量。
    @param allow_eviction 是否允许回收其它空闲环境。
    @param selected_kernel 原归档核验的内核。
    @param import_preparation 本次为原迁移目标的隔离准备。
    @return 私有绑定。
    """
    def gateway_configuration():
        configuration = runtime.gateway._request('GET', f'/admin/runtime/accounts/{gateway_id}/config')
        if configuration.get('platform') != 'antigravity' or configuration.get('auth_type') != 'oauth':
            raise ValueError('AGY平台归属无效')
        if wake and (configuration.get('status') != 'active' and not import_preparation
                or configuration.get('credential_state',{}).get('phase') != 'ready'
                or not update_open() and not system_maintenance and not UPDATE_GATE.continuing()):
            raise ValueError('AGY账号凭据或维护状态尚未就绪')
        return configuration
    row = lookup(runtime,gateway_id)
    if row is None and wake:
        gateway_configuration()
        row = register(runtime,gateway_id)
    if not row:
        return None
    if not wake and row['state']=='stopped':
        return None
    environment_id = row['environment_id']
    with runtime.environment_lock(environment_id):
        row = lookup(runtime,gateway_id)
        if row is None or row['environment_id'] != environment_id:
            raise ValueError('AGY原环境归属已变化')
        runtime._check_node_fence(row)
        configuration = gateway_configuration()
        if capacity_reserved and row['environment_id'] not in runtime.rollout_capacity_reservations:
            raise ValueError('账号更新尚未保留环境容量')
        account = account_input(configuration,row)
        previous = compatible_account_origin(runtime,row,gateway_id)
        release = previous['release'] if previous else configured_release(runtime)
        image = runtime.client.images.get(previous['image_id'] if previous else runtime.image)
        labels = image.attrs['Config'].get('Labels') or {}
        if not release or any(labels.get(key)!=value for key,value in {
                'vibebench.product':'v3','vibebench.role':'account','vibebench.release':release,
                'vibebench.isolation-version':str(ISOLATION_VERSION)}.items()):
            raise ValueError('AGY账号镜像身份或批次不一致')
        present = [bool(row.get(column)) for column in ROLE_COLUMNS.values()]
        if any(present) and not all(present):
            runtime._update(row,state='reconcile')
            raise ValueError('AGY环境角色登记需要对账')
        if row['state']=='reconcile':
            raise ValueError('AGY环境需要先对账')
        if selected_kernel is None:
            _apply_initial_preset(runtime, row, configuration)
        saved_kernel = selection(runtime, row)
        transitional_1520 = False
        transitional_meta = None
        if previous is not None and selected_kernel is None and all(present) and saved_kernel is not None:
            try:
                saved_meta = candidate_receipt(runtime._root(row), saved_kernel)
            except (OSError, ValueError):
                saved_meta = None
            if (isinstance(saved_meta, dict)
                    and saved_meta.get('backend') == TUI_BACKEND
                    and saved_meta.get('protocol_version') == 2
                    and saved_meta.get('source_version') == CANDIDATE_VERSION
                    and saved_meta.get('source_sha256') == CANDIDATE_SHA256):
                # 仅滚动升级授权（compatible_account_origin）下仍在运行的老镜像 1.5.20 V2 容器在后台排队重建前不断流；
                # 停机唤醒、新建、改选或重建均走下方现役 1.6.1 强制收敛。
                transitional_1520 = True
                transitional_meta = saved_meta
        desired = sender_config(configuration,json.loads(row['fingerprint_json']),labels,
                                allow_transitional_1520=transitional_1520)
        if transitional_1520:
            current_kernel, metadata = saved_kernel, transitional_meta
        else:
            current_kernel, metadata = request_kernel(runtime, row, image, selected_kernel or saved_kernel,
                                                       verify=selected_kernel is not None)
        if selected_kernel is not None and all(present) and saved_kernel != current_kernel:
            raise ValueError('目标 AGY 角色选择与归档内核身份不一致')
        desired = configured_paths(desired, current_kernel, metadata, labels,
                                   allow_transitional_1520=transitional_1520)
        if all(present):
            try:
                containers = {role:role_container(runtime,row,role) for role in ROLE_COLUMNS}
                for container in containers.values():
                    container.reload()
            except NotFound:
                runtime._update(row,state='reconcile')
                raise ValueError('AGY环境角色缺失') from None
            config = runtime.read_sender_configuration(row)
            previous_agy = config.get('agy') or {}
            if (desired.get('backend') == TUI_BACKEND and 'tui_catalog' in previous_agy
                    and previous_agy.get('adapter_revision') == desired['adapter_revision']):
                desired['tui_catalog'] = previous_agy['tui_catalog']
            old_image = any(container.attrs.get('Image') != image.attrs['Id'] for container in containers.values())
            running = [container.status == 'running' for container in containers.values()]
            from agy_capacity import pending_layout
            layout_current = config.get('agy') == desired or pending_layout(runtime, row, config.get('agy'), desired)
            if (old_image or saved_kernel != current_kernel) and wake and row['state']=='stopped' and not any(running):
                # 停止角色可以由正常唤醒重建。运行角色由原维护许可排空后再重建。
                # 仅升级前后均为同二进制（1.6.1）V2 TUI 后端时保留已封存对话库副本；跨二进制收敛干净重置。
                keep_v2_upgrade = (
                    previous_agy.get('backend') == TUI_BACKEND
                    and desired.get('backend') == TUI_BACKEND
                    and previous_agy.get('source_sha256') == desired.get('source_sha256')
                )
                stop_environment(runtime,row,remove=True,keep_upgrade=keep_v2_upgrade)
                present = [False] * len(ROLE_COLUMNS)
            elif old_image or not layout_current or config.get('proxy_source')!=runtime._proxy(account):
                raise ValueError('AGY资源或镜像已变化，请空闲重建环境')
            elif not all(running):
                if not wake:
                    return None
                if previous:
                    raise ValueError('原AGY环境尚未恢复，等待后台更新')
                with nullcontext() if capacity_reserved else runtime.capacity_lock:
                    if not capacity_reserved:
                        runtime._make_room(row, allow_eviction=allow_eviction)
                    for role in ('network','cli','sender'):
                        containers[role].start()
        if not any(present):
            if not wake:
                return None
            with nullcontext() if capacity_reserved else runtime.capacity_lock:
                if not capacity_reserved:
                    runtime._make_room(row, allow_eviction=allow_eviction)
                root=runtime._root(row)
                root.mkdir(parents=True,exist_ok=True,mode=0o700)
                for name in ('home','projects','workspaces','flows','controls','ca','cli','runtime'):
                    (root/name).mkdir(exist_ok=True,mode=0o700)
                for name in ('home','projects'):
                    os.chown(root/name,1000,1000,follow_symlinks=False)
                account['agy_sender']=desired
                create_environment(runtime,row,account,account_container_prefix(runtime.deployment,
                    node_key=runtime.node_key)+row['environment_id'],atomic_json)
        if wake:
            runtime._wait_network(row)
            until=time.monotonic()+30
            while True:
                try:
                    runtime._sender_active(row)
                    break
                except OSError:
                    if time.monotonic()>=until:
                        runtime._update(row,state='reconcile')
                        raise ValueError('AGY发送器尚未就绪') from None
                    time.sleep(.1)
            _complete_initial_preparation(runtime, row, 'ready')
        binding=runtime.read_sender_configuration(row)['binding']
        if binding['account_id']!=gateway_id or binding['environment_id']!=row['environment_id'] or binding['generation']!=row['generation'] or binding['release_id']!=role_release(runtime,row):
            raise ValueError('AGY传输绑定代次不一致')
        if supports_tool_continuation(runtime, row, current_kernel, labels):
            binding = {**binding, 'agy_tool_continuation_protocol': 1}
        if (labels.get('vibebench.agy-progress-prompt-protocol') == '1'
                and 'progress_prompt.py' in metadata['files']):
            binding = {**binding, 'agy_progress_prompt_protocol': 1}
        if (labels.get('vibebench.agy-subagent-prompt-protocol') == '1'
                and 'subagent_prompt.py' in metadata['files']):
            binding = {**binding, 'agy_subagent_prompt_protocol': 1}
        tui = desired.get('backend') == TUI_BACKEND
        if tui:
            binding = {**binding, 'agy_request_backend': TUI_BACKEND}
        # 发送器透传与 V2 内核起进程注入需同时具备，否则私有信封省略阈值并保持原厂默认。
        if (tui and labels.get('vibebench.agy-auto-compact-protocol') == '1'
                and 'auto_compact.py' in metadata['files']):
            binding = {**binding, 'agy_auto_compact_protocol': 1}
        # 发送器透传新代次、V2 内核在本机代答刷新，两者都具备时网关才为热续轮解析当前凭据。
        if (tui and labels.get('vibebench.agy-credential-relay-protocol') == '1'
                and 'token_relay.py' in metadata['files']):
            binding = {**binding, 'agy_credential_relay_protocol': 1}
        # 账号镜像具备独立 PDF 渲染依赖且已选 V2 内核包含 pdf_render.py 时，才放行 PDF 请求。
        if (tui and labels.get('vibebench.agy-pdf-render-protocol') == '1'
                and 'pdf_render.py' in metadata['files']):
            binding = {**binding, 'agy_pdf_render_protocol': 1}
        if tui and labels.get('vibebench.agy-generation-seconds') == '240':
            binding = {**binding, 'agy_generation_seconds': 240}
        if (tui and labels.get('vibebench.agy-tui-stream-seconds') == '1800'
                and 'tui_stream.py' in metadata['files']):
            binding = {**binding, 'agy_tui_stream_seconds': 1800}
        # 仅在账号发送器镜像明确声明支持内部 Zstd 请求体解压时下发能力位，旧镜像保持无压缩透传。
        if labels.get('vibebench.sender-body-zstd-protocol') == '1':
            binding = {**binding, 'sender_body_zstd_protocol': 1}
        return binding


# 与 V2 监督器 _find_upgrade_checkpoint() 向前检索 4 代（next_gen - 4 .. next_gen - 1）保持一致，
# 停机代次为 generation、下一代为 generation + 1，因此仅保留 generation - point_generation < 4 的副本，
# 既支撑连续 4 次空升恢复，又避免过窗旧库无限占盘。
_UPGRADE_GENERATION_WINDOW = 4


def _preserve_conversation(scope, generation, keep_only):
    """仅交接已结束的原生对话库，旧登录目录仍整体清理；在检索窗口内保留已有交接副本并淘汰过窗旧库。
    @param scope 已停机的会话目录。@param generation 已冻结代次。@param keep_only 仅保留已完成的交接。
    @return 成功时保留的文件名集合。"""
    def regular(path):
        info = path.lstat()
        return not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)

    manifest = scope / 'session.json'
    if not manifest.exists() or not regular(manifest) or manifest.stat().st_size > 2 * 1024 * 1024:
        return set()
    state = json.loads(manifest.read_bytes())
    if not isinstance(state, dict) or not isinstance(state.get('restart'), dict):
        return set()
    point = state['restart']
    point_generation = point.get('generation')
    if (type(point_generation) is not int or point_generation < 1
            or point_generation > generation
            or generation - point_generation >= _UPGRADE_GENERATION_WINDOW
            or point.get('revision') != scope.parent.name
            or point.get('source_sha256') != CANDIDATE_161_SHA256
            or state.keys() & {'uncertain_attempt', 'timed_out_input', 'client_history', 'stop_history_key'}
            or state.get('phase') != 'ready' and not (state.get('phase') == 'empty'
                and isinstance(state.get('parked_tool'), dict)
                and state['parked_tool'].get('expires_at_ms', 0) > time.time_ns() // 1_000_000)):
        return set()
    session, workspace = point['session'], point['workspace']
    if str(uuid.UUID(session)) != session or workspace is not None and not re.fullmatch('[a-f0-9]{32}', workspace):
        return set()
    names = {'upgrade.db', 'upgrade.db-wal'}
    dest = scope / 'upgrade.db'
    if dest.exists():
        # 会话在空闲期间经历多次升级时，保留前次已安全交接的 upgrade.db，避免连升两代丢缓存。
        return names if regular(dest) else set()
    if keep_only or point_generation != generation:
        return set()
    directory = scope / 'workspaces' / workspace if workspace else scope
    db = directory / 'home/.gemini/antigravity-cli/conversations' / (session + '.db')
    if db.resolve() != db or not db.exists() or not regular(db) or db.with_suffix('.db-journal').exists():
        return set()
    # 停机后没有并发写入。只移动该会话的主库与 WAL，最后发布主库，避免跨代复用半份历史。
    wal = db.with_suffix('.db-wal')
    if wal.exists():
        if not regular(wal):
            return set()
        os.replace(wal, scope / 'upgrade.db-wal')
    os.replace(db, dest)
    return names


def clear_work_copies(runtime, row: dict, *, upgrade=False, keep_upgrade=False) -> None:
    """在角色实际停止后清理派生进程及 AT 副本。
    @param runtime 现有运行时。@param row 原环境。@param upgrade 受管安装。
    @param keep_upgrade 已隔离节点的第二次摘除。@return 无。"""
    root=runtime._root(row)
    try:
        # 工作区随后整体删除，原厂 CLI 日志先移到工作区外，升级或重建后仍可排查。
        archive_cli_logs(root)
    except OSError:
        logging.getLogger(__name__).warning('AGY CLI 日志归档失败，继续清理工作区', exc_info=True)
    try:
        shutil.rmtree(root/'runtime/native/agy')
    except FileNotFoundError:
        pass
    sessions = root / 'runtime/native/agy-tui-sessions'
    if sessions.is_dir() and not sessions.is_symlink():
        for revision in sessions.iterdir():
            if not IDENTIFIER.fullmatch(revision.name) or revision.is_symlink() or not revision.is_dir():
                continue
            for scope in revision.iterdir():
                if not IDENTIFIER.fullmatch(scope.name) or scope.is_symlink() or not scope.is_dir():
                    continue
                retained = set()
                if upgrade or keep_upgrade:
                    try:
                        retained = _preserve_conversation(scope, row['generation'], keep_upgrade)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        logging.getLogger(__name__).warning('AGY 对话库交接失败，下轮使用原历史恢复')
                    # 分叉按公开历史精确定位。目录只含摘要索引，目标库另按身份和代次核对。
                    routes = scope / 'history-workspaces'
                    if routes.is_dir() and not routes.is_symlink():
                        retained.add(routes.name)
                # 清除原厂 HOME 和工具进程派生文件。保留原轮待核对与已取消的防重凭据。
                for path in scope.iterdir():
                    if path.name in ('session.json', 'cancelled', 'unresolved') or path.name in retained:
                        continue
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
    captures=root/'flows/api/agy-prepared'
    if captures.is_dir() and not captures.is_symlink():
        for folder in captures.iterdir():
            # 旧工作目录用 UUID hex 命名。共享采集目录由快照保留策略独立管理。
            if not re.fullmatch('[0-9a-f]{32}',folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            shutil.rmtree(folder/'home',ignore_errors=True)
            if not (folder/'retired.json').is_file():
                atomic_json(folder/'retired.json',{'retired_at':time.time()})


def stop_environment(runtime, row: dict, *, remove: bool, retire_initial: bool = True,
                     upgrade: bool = False, keep_upgrade: bool = False) -> None:
    """在实际停止反重力角色后清理派生状态。@param runtime 现有运行时。@param row 已排空的环境。
    @param remove 是否移除原角色。@param retire_initial 是否结束首启资格。
    @param upgrade 受管安装。@param keep_upgrade 仅保留已交接的同版对话库。@return 无。"""
    runtime._stop_environment(row,remove=remove)
    # Docker 停机可能直接终止监督进程。旧启动记录属于已停止的进程，会误拦后续唤醒。
    clear_work_copies(runtime,row,upgrade=upgrade,keep_upgrade=keep_upgrade)
    if retire_initial:
        _complete_initial_preparation(runtime, row, 'stopped')
    else:
        runtime._update(row, state='stopped')


def quiesce(runtime, row: dict, proof: dict) -> None:
    """复用现有配置事务许可，收口代理或资源变更前的空闲角色。@param runtime 运行时。@param row 原AGY环境。@param proof 原网关许可。@return 无。"""
    with runtime.environment_lock(row['environment_id']):
        snapshot=runtime.gateway._request('GET',f"/admin/runtime/accounts/{row['gateway_account_id']}/lease")
        lease=snapshot.get('lease')
        if not lease or not lease.get('exclusive',True) or lease.get('owner')!=proof.get('owner') or lease.get('generation')!=proof.get('generation') or snapshot.get('active'):
            raise ValueError('AGY配置事务许可已变化')
        if runtime._running_sender_active(row):
            raise ValueError('AGY原生请求或工具轮仍在执行')
        # 配置事务完成后，新登记的环境仍能使用更新后的配置首次启动。
        stop_environment(runtime, row, remove=True, retire_initial=False)


def maintenance(runtime, row: dict, operation: str) -> None:
    """使用现有账号维护许可停止或重建AGY环境。@param runtime 现有运行时。@param row 原环境。@param operation 固定操作。@return 无。"""
    if operation not in ('stop','rebuild','reconcile'):
        raise ValueError('AGY环境支持停止、重建和对账')
    owner='maintenance:'+uuid.uuid4().hex
    path=f"/admin/runtime/accounts/{row['gateway_account_id']}/lease"
    lease=runtime.gateway._request('POST',path,{'operation':'prepare','owner':owner})
    proof=lease.get('lease')
    if not isinstance(proof,dict) or proof.get('owner')!=owner:
        raise RuntimeBusy('AGY维护许可尚未取得')
    try:
        if lease.get('active') or lease.get('waiting'):
            raise RuntimeBusy('AGY仍有原生请求或工具轮')
        if runtime._running_sender_active(row):
            if operation!='reconcile':
                raise RuntimeBusy('AGY仍有原生请求或工具轮')
            actual=summary(runtime,row)
            if actual.get('reconcile_allowed') is not True:
                raise RuntimeBusy('AGY原生控制仍有有效工作，等待原截止收口')
        runtime.gateway._request('POST',path,{'operation':'claim','owner':owner,'generation':proof['generation']})
        stop_environment(runtime,row,remove=operation in ('rebuild','reconcile'))
    finally:
        runtime.gateway._request('POST',path,{'operation':'release','owner':owner,'generation':proof['generation']})
