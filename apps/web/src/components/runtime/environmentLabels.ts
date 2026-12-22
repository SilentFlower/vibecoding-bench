import type { RuntimeEnvironment } from './runtimeApi';

/** 环境卡片和详情共用的实际容器角色。 */
export const environmentRoles = [
  { id: 'cli', label: 'CLI', statusLabel: 'CLI 状态' },
  { id: 'sender', label: '发送器', statusLabel: '发送器状态' },
  { id: 'network', label: '网络', statusLabel: '网络状态' },
] as const;

const roleStatusLabels = new Map([
  ['running', '运行中'], ['exited', '已退出'], ['stopped', '已停止'], ['created', '已创建'], ['restarting', '重启中'], ['missing', '未创建'],
  ['未创建', '未创建'], ['缺失', '缺失'], ['归属或批次不匹配', '归属或批次不匹配'], ['状态未知', '状态未知'],
]);

/** 显示实际容器角色状态。@param status 服务端状态。@return 状态文案。 */
export function environmentRoleStatus(status?: string): string {
  return roleStatusLabels.get(status ?? '') ?? '未知';
}

/** 显示网关回报的生效请求内核。@param backend 当前后端。@return 内核名称或未观测。 */
export function requestBackendLabel(backend: RuntimeEnvironment['request_backend']): string {
  if (backend === 'tui_v2') return '交互运行时 V2';
  if (backend === 'native293') return '原生运行时 V1';
  if (backend === 'legacy') return '原有转发';
  return '未观测';
}

/** 显示发送器实际报告的反重力版本。@param runtime 当前代次的运行观测。@return 版本或未观测。 */
export function agyVersionLabel(runtime: RuntimeEnvironment['agy_runtime']): string {
  return runtime?.loaded_kernel === undefined ? '未观测' : runtime.version || '未观测';
}

/** 既有运行时状态的中文含义。 */
export const criuStates:Record<string,string> = {disabled: '已关闭', not_installed: '镜像待升级', requires_rebuild: '待应用',
  preparing: '模板准备中', waiting: '等待准备模板', ready: '模板已就绪', unavailable: '当前使用普通启动', unknown: '状态待核对'};

/** 既有运行时状态的中文含义。 */
export const criuReasons:Record<string,string> = {legacy_backend: '当前为普通发送后端', platform_disabled: '平台已关闭加速',
  account_disabled: '账号已手动关闭', image_unsupported: '当前账号镜像尚未安装恢复器',
  memory_budget: '当前发送器内存额度不足以恢复，继续普通启动', container_rebuild_required: '空闲应用设置后启用恢复入口',
  controller_preflight_failed: '恢复环境预检失败，继续普通启动', controller_unavailable: '恢复器暂不可用',
  kernel_unsupported: '当前内核尚未支持恢复，请选择配套新版', template_failed: '模板准备失败',
  template_preparing: '后台正在准备零模型模板', telemetry_missing: '当前版本尚未提供恢复状态',
  telemetry_stale: '状态已过期，等待同代巡检', binding_unverified: '环境绑定待核对',
  identity_changed: '账号身份已变化，等待重新准备', environment_stopped: '环境已停止', read_failed: '恢复状态读取失败'};

/** 既有运行时状态的中文含义。 */
export const preparationReasons:Record<string,string> = {identity_changed: '运行身份已变化', worker_unavailable: '进程退出或管道异常',
    check_expired: '最近检查已过期', check_failed: '状态检查失败', preparation_failed: '本地准备失败',
    invalidated: '准备已失效', capability_unknown: '原生能力待核对', binding_unverified: '最近快照属于其他环境或内核代次，等待当前代次检查',
    read_failed: '准备状态读取失败', snapshot_missing: '尚未收到本账号的准备快照',
    snapshot_pending: '等待首次检查返回当前环境快照',
    backend_pending: '已选择原生运行时，等待环境准备',
    runtime_unavailable: '此版本的准备状态暂不可用', runtime_not_installed: '当前镜像尚未安装此版本运行时',
    native_sender_budget_missing: '原生发送器内存预算尚未配置，请配置后重试',
    native_sender_budget_insufficient: '原生发送器内存预算不足以覆盖当前并发，请调整后重试',
    account_memory_insufficient: '账号总内存不足以容纳网络、原生发送器和 CLI，请调整后重试',
    maintenance: '账号正在维护', system_maintenance: '平台更新中，结束后自动准备', sleeping: '环境休眠', disabled: '账号已停用'};

/** 反重力后台准备原因的中文说明。 */
export const agyPreparationReasons: Record<string, string> = {
  waiting_capacity: '等待节点容量',
  account_disabled: '账号已停用',
  credentials_not_ready: '等待凭据就绪',
  node_paused: '所属节点已暂停接单',
  node_transition: '所属节点正在切换',
  environment_unavailable: '环境状态待核对',
  agy_environment_unavailable: '环境登记或绑定暂不可用',
  orchestrator_upgrade_required: '编排服务需升级',
  environment_prepare_failed: '运行组件启动失败',
  agy_status_failed: '读取进程状态失败',
  agy_credentials_unavailable: '运行凭据暂不可用',
  agy_warm_failed: '热进程启动失败',
  agy_retired_kernel: 'AGY 1.5.20 / V1 / 1.5.9 请求内核已退役，请切换或重建为 1.6.1 V2',
  sender_upgrade_required: '发送器需升级',
};

/** 既有运行时状态的中文含义。 */
export const tlsStates:Record<string,string> = {not_installed: '需系统更新安装采集器', disabled: '已关闭', stopped: '停止待启动', preparing: '准备中', ready: '已就绪', unavailable: '暂不可用'};

/** 既有运行时状态的中文含义。 */
export const tlsReasons:Record<string,string> = {OBSERVER_NOT_CONFIGURED: '采集器尚未安装', OBSERVER_STATUS_STALE: '检查结果已过期',
    EXTERNAL_PROVIDER_TLS_UNOBSERVED: 'V2 提供方的对外 TLS 写出尚未接入采集',
    OBSERVER_STATUS_UNAVAILABLE: '等待实际检查', IMAGE_NOT_ADMITTED: '当前内核尚未准入',
    PROBE_ATTACH_FAILED: '探针附着失败', BPF_LOAD_FAILED: '探针加载失败',
    OBSERVER_FAILED: '采集器已退出', CAPTURE_PREPARING: '后台准备中'};
const tuiV2UnavailableLabels = new Map([
  ['account_inactive', '当前账号未启用'],
  ['oauth_required', '交互运行时 V2 需要 OAuth 授权'],
  ['proxy_required', '交互运行时 V2 需要账号代理'],
  ['not_configured', '账号环境尚未配置 V2 发送器'],
  ['not_running', '账号发送器尚未运行，保存 V2 时会尝试准备'],
  ['binding_unverified', 'V2 账号与运行环境绑定待核对'],
  ['messages_tool_and_usage_events_unavailable', '当前发送器缺少新版 V2 交互事件能力'],
  ['readiness_config', 'V2 发送器配置待核对'],
  ['readiness_ledger', 'V2 发送器账本待核对'],
  ['readiness_source', 'V2 交互 CLI 或受管策略未就绪'],
  ['direct_unavailable', '当前发送器缺少 CLI 直发能力'],
]);

/** 显示 V2 准备阶段返回的原因。@param reason 受控原因。@return 用户可见说明。 */
export function tuiV2UnavailableLabel(reason?: string | null): string {
  return tuiV2UnavailableLabels.get(reason ?? '') ?? 'V2 发送器就绪状态待核对';
}

/** 按当前环境的发送器回执显示 V2。@param value 实际回执。@return 就绪与会话状态。 */
export function tuiRuntimeLabel(value: RuntimeEnvironment['tui_runtime']): string {
  if (!value) return 'V2 运行状态未观测';
  if (!value.ready) return value.reason ? tuiV2UnavailableLabel(value.reason) : 'V2 发送器未就绪';
  if (value.direct === false) return tuiV2UnavailableLabel('direct_unavailable');
  if (value.idle == null) return 'V2 发送器就绪';
  return value.idle ? 'V2 会话空闲' : 'V2 会话使用中';
}

/** 显示环境实际安装表中的版本。@param environment 环境安装表和观测来源。@return 安装版本或空状态。 */
export function installedCliLabel({ cli_versions, node_observed, login_draft }: Pick<RuntimeEnvironment, 'cli_versions' | 'node_observed' | 'login_draft'>): string {
  // 节点失联和登录草稿的接口空表只是占位，无法确认安装状态。
  if (node_observed === false || login_draft || !Array.isArray(cli_versions)) return '未观测';
  return cli_versions.length ? cli_versions.join(' / ') : '未安装';
}
