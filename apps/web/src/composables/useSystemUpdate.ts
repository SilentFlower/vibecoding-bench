import { computed, ref } from 'vue';
import { createSharedComposable } from '@vueuse/core';
import {
  api,
  type SystemTuiReceiptPage,
  type SystemUpdateCatalog,
  type SystemUpdateEvent,
  type SystemUpdateOperation,
  type SystemUpdateRelease,
  type SystemUpdateStatus,
} from '../api';
import { parsePlatformVersion } from '../lib/platformVersion';
import { UPDATE_PHASE_LABELS, databaseLabel, migrationStateLabel, snapshotLabel } from '../lib/updateSteps';

/** 终端日志流的一条展示行（来自宿主 SSE 或轮询降级合成）。 */
export interface SystemUpdateLogRow {
  key: string
  id: number | null
  ts: string
  step: string
  level: 'info' | 'success' | 'warning' | 'error'
  message: string
}

/** 实时连接模式：SSE 实时 / 轮询降级 / 切换重连 / 空闲。 */
export type UpdateStreamState = 'idle' | 'connecting' | 'live' | 'polling' | 'reconnecting';

interface RestartWatch {
  operationId: string
  targetRelease: string
  targetLabel: string
  previousInstanceId: string | null
}

const MAX_LOG_ROWS = 200;
const DOWNLOAD_COMPONENTS: Record<string, string> = {
  control: '平台与网关镜像',
  account: '账号运行镜像',
  bundle: '离线镜像包',
};
const NODE_STRATEGY_LABELS: Record<string, string> = {
  cached: '命中缓存',
  registry: 'GHCR 增量拉取',
  ssh: 'SSH 传输',
  ssh_fallback: '降级 SSH 传输',
};

/** 将字节数格式化为可读二进制容量。@param bytes 字节数。@return 可读容量文本。 */
export function formatTransferSize(bytes: number): string {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit++;
  }
  return value.toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + ' ' + units[unit];
}

/**
 * 解析单个 SSE 事件帧，提取可选 id 与 JSON 载荷。
 * @param frame 以空行分隔的单个 SSE 文本块。
 * @return 解析后的事件对象；心跳注释或无效帧返回 null。
 */
function parseSseFrame(frame: string): SystemUpdateEvent | null {
  let id: number | null = null;
  const dataLines: string[] = [];
  for (const rawLine of frame.split(/\r?\n/)) {
    if (!rawLine || rawLine.startsWith(':')) continue;
    const colon = rawLine.indexOf(':');
    const field = colon >= 0 ? rawLine.slice(0, colon) : rawLine;
    const value = colon >= 0 ? rawLine.slice(colon + 1).replace(/^ /, '') : '';
    if (field === 'id') {
      const parsed = Number(value);
      if (Number.isSafeInteger(parsed) && parsed > 0) id = parsed;
    } else if (field === 'data') {
      dataLines.push(value);
    }
  }
  if (!dataLines.length) return null;
  try {
    const parsed = JSON.parse(dataLines.join('\n')) as Partial<SystemUpdateEvent>;
    if (typeof parsed !== 'object' || parsed === null || typeof parsed.message !== 'string') return null;
    const eventId = typeof parsed.id === 'number' && Number.isSafeInteger(parsed.id) ? parsed.id : id;
    if (eventId == null) return null;
    return {
      id: eventId,
      ts: typeof parsed.ts === 'string' ? parsed.ts : new Date().toISOString(),
      operation_id: parsed.operation_id ?? null,
      step: typeof parsed.step === 'string' ? parsed.step : 'update',
      level: parsed.level === 'success' || parsed.level === 'warning' || parsed.level === 'error' ? parsed.level : 'info',
      message: parsed.message,
      progress_percent: typeof parsed.progress_percent === 'number' ? parsed.progress_percent : undefined,
    };
  } catch {
    return null;
  }
}

/**
 * 宿主不支持 SSE 或尚无推送事件时，由状态快照合成可读终端日志行，保证混版兼容不黑箱。
 * @param operation 当前更新操作。
 * @return 按先后顺序合成的脱敏日志行。
 */
function synthesizeOperationLogs(operation: SystemUpdateOperation | null): SystemUpdateLogRow[] {
  if (!operation) return [];
  const rows: SystemUpdateLogRow[] = [];
  for (const [index, step] of (operation.steps ?? []).entries()) {
    const label = step.phase === 'draining' && operation.fast_transition
      ? '正在关闭推理连接'
      : (UPDATE_PHASE_LABELS[step.phase] ?? step.phase);
    const level: SystemUpdateLogRow['level'] = step.phase === 'succeeded' || step.phase === 'prepared'
      ? 'success'
      : step.phase === 'failed' || step.phase === 'reconcile'
        ? 'error'
        : step.phase === 'restoring' || step.phase === 'restoring_data' || step.phase === 'restored'
          ? 'warning'
          : 'info';
    let detail = label;
    if (step.phase === 'snapshotting' && operation.database_snapshot) {
      detail = `${label} · ${snapshotLabel(operation.database_snapshot)}`;
    } else if (step.phase === 'migrating' && operation.database_migrations) {
      const summary = Object.entries(operation.database_migrations)
        .map(([name, item]) => `${databaseLabel(name)} ${migrationStateLabel(item.state)}`)
        .join(' · ');
      if (summary) detail = `${label} · ${summary}`;
    } else if ((step.phase === 'failed' || step.phase === 'restored' || step.phase === 'reconcile') && operation.error) {
      detail = `${label}：${operation.error}`;
    }
    rows.push({
      key: `step:${operation.operation_id}:${index}:${step.phase}`,
      id: null,
      ts: step.at,
      step: step.phase,
      level,
      message: detail,
    });
  }
  const download = operation.phase === 'preparing' ? operation.download_progress : null;
  if (download) {
    const comp = DOWNLOAD_COMPONENTS[download.component] ?? download.component;
    const speed = download.bytes_per_second && download.bytes_per_second > 0
      ? ` · ${formatTransferSize(download.bytes_per_second)}/s`
      : '';
    let message = `${comp}：${download.state === 'cached' ? '命中本地缓存' : download.state === 'loading' ? '正在解包' : download.state === 'verifying' ? '正在校验' : '下载中'}`;
    if (download.downloaded_bytes != null) {
      const pct = download.total_bytes && download.total_bytes > 0 && download.downloaded_bytes <= download.total_bytes
        ? ` (${Math.floor(download.downloaded_bytes / download.total_bytes * 100)}%)`
        : '';
      const total = download.total_bytes != null ? ` / ${formatTransferSize(download.total_bytes)}` : '';
      message = `${comp}：已传输 ${formatTransferSize(download.downloaded_bytes)}${total}${pct}${speed}`;
    }
    rows.push({
      key: `dl:${operation.operation_id}:${download.component}:${download.state}`,
      id: null,
      ts: operation.updated_at,
      step: 'download',
      level: 'info',
      message,
    });
  }
  for (const node of operation.cluster_nodes?.nodes ?? []) {
    const phase = node.preparation?.phase ?? node.phase;
    if (phase === 'background') continue;
    const name = node.name ?? `节点 ${node.node_id}`;
    const strategy = node.strategy ? `（${NODE_STRATEGY_LABELS[node.strategy] ?? node.strategy}）` : '';
    const level: SystemUpdateLogRow['level'] = phase === 'prefetched' || phase === 'prepared'
      ? 'success'
      : phase === 'failed' || phase === 'waiting'
        ? 'warning'
        : 'info';
    const desc = phase === 'prefetched' || phase === 'prepared'
      ? `节点 ${name} 目标镜像已就绪${strategy}`
      : phase === 'prefetching'
        ? `节点 ${name} 正在准备目标镜像${strategy}`
        : `节点 ${name}：${node.preparation?.reason || phase}`;
    rows.push({
      key: `node:${operation.operation_id}:${node.node_id}:${phase}`,
      id: null,
      ts: operation.updated_at,
      step: 'node',
      level,
      message: desc,
    });
  }
  return rows.slice(-MAX_LOG_ROWS);
}

/**
 * 全局共享的系统更新状态机：统一驱动侧栏角标与更新弹窗，支持关窗后后台续追、SSE 实时日志流与重启安全自动重载。
 * @return 响应式更新状态与生命周期方法。
 */
export const useSystemUpdate = createSharedComposable(() => {
  const status = ref<SystemUpdateStatus | null>(null);
  const catalog = ref<SystemUpdateCatalog | null>(null);
  const error = ref('');
  const catalogError = ref('');
  const loading = ref(true);
  const checking = ref(false);
  const failures = ref(0);
  const followed = ref('');
  const dismissedPrepared = ref('');

  const receipts = ref<SystemTuiReceiptPage | null>(null);
  const receiptAfter = ref('');
  const receiptError = ref('');

  const instanceId = ref<string | null>(null);
  const probeVersion = ref<string | null>(null);
  const streamState = ref<UpdateStreamState>('idle');
  const sseUnsupported = ref(false);
  const sseEvents = ref<SystemUpdateEvent[]>([]);
  let lastEventId = 0;
  let lastEventStreamId: string | null = null;

  const restartWatch = ref<RestartWatch | null>(null);
  const autoReloading = ref(false);
  const autoReloadMessage = ref('');

  let dialogCount = 0;
  let pollTimer: ReturnType<typeof setTimeout> | undefined;
  let sseReconnectTimer: ReturnType<typeof setTimeout> | undefined;
  let reloadTimer: ReturnType<typeof setTimeout> | undefined;
  let statusController: AbortController | undefined;
  let catalogController: AbortController | undefined;
  let receiptController: AbortController | undefined;
  let sseController: AbortController | undefined;
  let versionController: AbortController | undefined;
  let previousWaitingForAdmission = false;
  let previousRevision: string | undefined;
  let previousPhase: string | undefined;
  let previousRelease: string | undefined;

  const progress = computed(() => status.value?.operation ?? null);
  const latestRelease = computed<SystemUpdateRelease | undefined>(() => catalog.value?.releases[0]);
  const updateAvailable = computed(() => !!latestRelease.value && !!status.value?.installed && latestRelease.value.release !== status.value.current_release);
  const rollout = computed(() => status.value?.account_rollout ?? null);
  const rolloutActive = computed(() => rollout.value?.tui_kernel === 'waiting'
    || !!rollout.value?.accounts.some(item => item.state === 'queued' || item.state === 'updating'));
  const nodePrefetchActive = computed(() => progress.value?.cluster_nodes?.phase === 'prefetching');
  const preparedCandidate = computed(() => {
    const latest = latestRelease.value;
    const prepared = status.value?.prepared_candidate;
    if (!latest || !prepared) return null;
    return prepared.target_release === latest.release && prepared.manifest_sha256 === latest.manifest_sha256 ? prepared : null;
  });

  /** 当前是否处于需要阻止误关弹窗的切换/自动重载窗口（不包括可随时取消的 draining 排空阶段）。 */
  const cutoverLocked = computed(() => {
    if (autoReloading.value) return true;
    if (!restartWatch.value) return false;
    const op = progress.value;
    if (failures.value > 0 && waitingForAdmission()) return true;
    return !!status.value?.busy && !!op && op.operation_id === restartWatch.value.operationId
      && !['preparing', 'draining', 'prepared'].includes(op.phase);
  });

  /** 侧栏紧凑状态投影：仅在后台存在活跃操作或已就绪待重启时提供紧凑提示。 */
  const sidebarBadge = computed<{ state: 'idle' | 'downloading' | 'prepared' | 'updating'; label: string | null }>(() => {
    const op = progress.value;
    if (status.value?.busy && op) {
      if (op.phase === 'preparing') {
        const dl = op.download_progress;
        if (dl?.downloaded_bytes != null && dl.total_bytes && dl.total_bytes > 0 && dl.downloaded_bytes <= dl.total_bytes) {
          return { state: 'downloading', label: `${Math.floor(dl.downloaded_bytes / dl.total_bytes * 100)}%` };
        }
        return { state: 'downloading', label: '下载中' };
      }
      return { state: 'updating', label: '更新中' };
    }
    if (preparedCandidate.value?.fast_transition) {
      return { state: 'prepared', label: '待重启' };
    }
    return { state: 'idle', label: null };
  });

  /** 展示给终端日志卡的行列表：优先使用真实 SSE 推送事件，未收到时由状态快照自动合成。 */
  const terminalLogs = computed<SystemUpdateLogRow[]>(() => {
    const op = progress.value;
    const matched = op
      ? sseEvents.value.filter(item => !item.operation_id || item.operation_id === op.operation_id)
      : sseEvents.value;
    if (matched.length > 0) {
      return matched.slice(-MAX_LOG_ROWS).map(item => ({
        key: `sse:${item.id}`,
        id: item.id,
        ts: item.ts,
        step: item.step,
        level: item.level,
        message: item.message,
      }));
    }
    return synthesizeOperationLogs(op);
  });

  /** 是否存在需要关窗后继续在后台跟踪的活动。@return 为真时保持后台跟踪。 */
  function hasBackgroundActivity(): boolean {
    return Boolean(
      status.value?.busy
      || nodePrefetchActive.value
      || rolloutActive.value
      || restartWatch.value
      || autoReloading.value,
    );
  }

  /** 判断当前是否在等本次切换恢复接单。@return 需要短间隔探活时为真。 */
  function waitingForAdmission(): boolean {
    if (followed.value && progress.value?.operation_id !== followed.value) return true;
    return !!status.value?.busy && progress.value?.action !== 'prepare' && !progress.value?.admission_reopened_at;
  }

  /** 读取平台版本与 X-V3-Instance-Id 进程实例头。@return 探活结果。 */
  async function probeInstance(): Promise<{ version: string | null; instanceId: string | null }> {
    versionController?.abort();
    const current = new AbortController();
    versionController = current;
    try {
      const result = await api.systemPlatformVersionWithInstance(current.signal);
      if (current.signal.aborted) return { version: probeVersion.value, instanceId: instanceId.value };
      probeVersion.value = parsePlatformVersion(result.version);
      if (result.instanceId) instanceId.value = result.instanceId;
      return { version: probeVersion.value, instanceId: result.instanceId };
    } catch {
      return { version: probeVersion.value, instanceId: null };
    } finally {
      if (versionController === current) versionController = undefined;
    }
  }

  /** 核对重启切换是否已真正完成至新版本实例；失败回滚（restored/failed/cancelled/reconcile）绝不误刷新。 */
  async function evaluateRestartWatch(current: SystemUpdateStatus): Promise<void> {
    const watch = restartWatch.value;
    if (!watch || autoReloading.value) return;
    const op = current.operation;
    if (!op || op.operation_id !== watch.operationId) {
      if (!current.busy) restartWatch.value = null;
      return;
    }
    // 候选失败回滚、取消或待对账：立即解除锁定并停留在结果页，绝不误判为升级成功。
    if (['restored', 'failed', 'cancelled', 'reconcile'].includes(op.phase)) {
      restartWatch.value = null;
      return;
    }
    if (op.phase === 'succeeded' && !current.busy && current.current_release === watch.targetRelease) {
      if (!watch.previousInstanceId) {
        // 旧后端未返回 X-V3-Instance-Id 响应头时，不做自动重载，保持完成页按钮。
        restartWatch.value = null;
        return;
      }
      const probed = await probeInstance();
      if (probed.instanceId && probed.instanceId !== watch.previousInstanceId) {
        autoReloading.value = true;
        const versionLabel = probed.version || watch.targetLabel;
        autoReloadMessage.value = `已切换到 ${versionLabel}，正在刷新页面加载新版控制台…`;
        clearTimeout(reloadTimer);
        reloadTimer = setTimeout(() => {
          window.location.reload();
        }, 800);
      }
    }
  }

  /** 关闭当前 SSE 订阅连接与重连定时器。@return 无。 */
  function disconnectEvents(): void {
    clearTimeout(sseReconnectTimer);
    sseReconnectTimer = undefined;
    sseController?.abort();
    sseController = undefined;
    if (streamState.value !== 'idle') {
      streamState.value = sseUnsupported.value ? 'polling' : 'idle';
    }
  }

  /** 推入一条去重后的 SSE 事件并维持 200 条上限。@param event 新事件。@return 无。 */
  function appendEvent(event: SystemUpdateEvent): void {
    if (event.id > lastEventId) lastEventId = event.id;
    if (sseEvents.value.some(existing => existing.id === event.id)) return;
    const next = [...sseEvents.value, event];
    sseEvents.value = next.length > MAX_LOG_ROWS ? next.slice(-MAX_LOG_ROWS) : next;
  }

  /**
   * 连接或预连宿主 SSE 实时事件流；旧宿主返回 404 时静默标记降级至轮询。
   * @param waitUpToMs 最多等待握手响应的毫秒数（0 表示不等待）。
   * @return 握手完成或超时后返回。
   */
  async function connectEvents(waitUpToMs = 0): Promise<void> {
    if (sseUnsupported.value) {
      streamState.value = 'polling';
      return;
    }
    if (sseController) return;
    clearTimeout(sseReconnectTimer);
    sseReconnectTimer = undefined;
    const controller = new AbortController();
    sseController = controller;
    streamState.value = failures.value > 0 ? 'reconnecting' : 'connecting';

    let settleHandshake: (() => void) | undefined;
    const handshake = new Promise<void>(resolve => {
      settleHandshake = resolve;
    });
    const finishHandshake = (): void => {
      if (settleHandshake) {
        settleHandshake();
        settleHandshake = undefined;
      }
    };

    let resetReconnect = false;
    const runStream = async (): Promise<void> => {
      try {
        const requestCursor = lastEventId;
        const res = await api.openSystemUpdateEvents(requestCursor, controller.signal);
        if (controller.signal.aborted) return;
        const contentType = res.headers.get('content-type') ?? '';
        if (res.status === 404 || res.status === 405 || (res.ok && !contentType.includes('text/event-stream'))) {
          sseUnsupported.value = true;
          streamState.value = 'polling';
          finishHandshake();
          return;
        }
        if (!res.ok || !res.body) {
          streamState.value = waitingForAdmission() || restartWatch.value ? 'reconnecting' : 'polling';
          finishHandshake();
          return;
        }
        // 宿主更新器重启后事件序号归零，通过 X-V3-Event-Stream-Id 识别换代并清空旧游标与去重缓存。
        const streamId = res.headers.get('x-v3-event-stream-id')?.trim() || null;
        if (streamId && lastEventStreamId && streamId !== lastEventStreamId) {
          lastEventId = 0;
          sseEvents.value = [];
          lastEventStreamId = streamId;
          if (requestCursor > 0) {
            // 本次握手携带了旧进程游标，若新进程序号已大于等于旧游标会漏掉早期事件；取消当前流并立刻以 0 游标重连。
            resetReconnect = true;
            await res.body.cancel().catch(() => {});
            return;
          }
        }
        if (streamId) lastEventStreamId = streamId;
        streamState.value = 'live';
        finishHandshake();
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (!controller.signal.aborted) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() ?? '';
          for (const frame of frames) {
            const event = parseSseFrame(frame);
            if (event) appendEvent(event);
          }
        }
      } catch {
        // 网络抖动或控制容器重启期间连接中断，由下方重连调度恢复。
      } finally {
        finishHandshake();
        if (sseController === controller) sseController = undefined;
        if (!controller.signal.aborted && !sseUnsupported.value && (dialogCount > 0 || hasBackgroundActivity())) {
          if (resetReconnect) {
            void connectEvents(0);
          } else {
            streamState.value = waitingForAdmission() || restartWatch.value ? 'reconnecting' : 'polling';
            sseReconnectTimer = setTimeout(() => {
              if (!sseUnsupported.value && (dialogCount > 0 || hasBackgroundActivity())) {
                void connectEvents(0);
              }
            }, 1500);
          }
        } else if (!sseUnsupported.value && dialogCount === 0 && !hasBackgroundActivity()) {
          streamState.value = 'idle';
        }
      }
    };

    void runStream();
    if (waitUpToMs > 0) {
      await Promise.race([
        handshake,
        new Promise<void>(resolve => setTimeout(resolve, waitUpToMs)),
      ]);
    }
  }

  /** 独立读取受信发布目录。@return 本次目录读取完成。 */
  async function refreshCatalog(): Promise<void> {
    if (catalogController) return;
    catalogController = new AbortController();
    const signal = catalogController.signal;
    try {
      const available = await api.systemUpdateReleases(signal);
      if (signal.aborted || !status.value?.installed) return;
      catalog.value = available;
      catalogError.value = '';
    } catch (cause) {
      if (signal.aborted || !status.value?.installed) return;
      if (catalog.value) catalog.value = { ...catalog.value, fresh: false };
      catalogError.value = cause instanceof Error ? cause.message : '版本列表暂不可用';
    } finally {
      if (catalogController?.signal === signal) catalogController = undefined;
    }
  }

  /** 独立读取 V2 待核对工具回执。@param after 页游标。@param replace 强制刷新。@return 读取完成。 */
  async function loadReceipts(after: string, replace = false): Promise<void> {
    if (receiptController && after === receiptAfter.value && !replace) return;
    receiptController?.abort();
    const current = new AbortController();
    receiptController = current;
    receiptAfter.value = after;
    try {
      const page = await api.systemTuiReceipts(after, current.signal);
      if (!current.signal.aborted) {
        receipts.value = page;
        receiptError.value = '';
      }
    } catch {
      if (!current.signal.aborted) receiptError.value = '工具回执状态暂不可用';
    } finally {
      if (receiptController === current) receiptController = undefined;
    }
  }

  /** 安排下一次状态轮询。@return 无。 */
  function schedulePoll(): void {
    clearTimeout(pollTimer);
    pollTimer = undefined;
    if (dialogCount === 0 && !hasBackgroundActivity()) return;
    const delay = restartWatch.value && waitingForAdmission()
      ? 500
      : waitingForAdmission()
        ? 1000
        : failures.value
          ? Math.min(30000, 2000 * 2 ** Math.min(failures.value, 4))
          : status.value?.busy || catalog.value?.checking || rolloutActive.value || nodePrefetchActive.value
            ? 2000
            : 10000;
    pollTimer = setTimeout(() => { void refresh(false); }, delay);
  }

  /**
   * 刷新更新器状态，按需联动目录、回执、SSE 与重启换代校验。
   * @param forceCatalog 是否强制刷新版本目录。
   * @return 本轮刷新完成。
   */
  async function refresh(forceCatalog = false): Promise<void> {
    clearTimeout(pollTimer);
    pollTimer = undefined;
    if (statusController) return;
    const currentCtrl = new AbortController();
    statusController = currentCtrl;
    try {
      const current = await api.systemUpdateStatus(currentCtrl.signal);
      if (currentCtrl.signal.aborted) return;
      const revisionChanged = current.revision !== previousRevision;
      const phaseChanged = current.operation?.phase !== previousPhase;
      const releaseChanged = current.current_release !== previousRelease;
      status.value = current;
      if (current.busy && current.operation) {
        followed.value = current.operation.operation_id;
      }
      error.value = '';
      failures.value = 0;
      const nowWaiting = waitingForAdmission();
      const leftWaiting = previousWaitingForAdmission && !nowWaiting;
      previousWaitingForAdmission = nowWaiting;
      previousRevision = current.revision;
      previousPhase = current.operation?.phase;
      previousRelease = current.current_release;

      if (!current.installed) {
        catalogController?.abort();
        catalog.value = null;
        catalogError.value = '';
        disconnectEvents();
      } else {
        if (!nowWaiting && (dialogCount > 0 || forceCatalog || leftWaiting || releaseChanged || catalog.value?.checking)) {
          if (forceCatalog || leftWaiting || !catalog.value || !catalog.value.fresh || catalog.value.checking || revisionChanged || phaseChanged || releaseChanged) {
            void refreshCatalog();
          }
          if (dialogCount > 0 && (forceCatalog || leftWaiting || revisionChanged || phaseChanged || !receipts.value)) {
            void loadReceipts(receiptAfter.value);
          }
        }
        if (((current.busy && current.operation) || nodePrefetchActive.value || rolloutActive.value) && !sseUnsupported.value && (dialogCount > 0 || hasBackgroundActivity())) {
          void connectEvents(0);
        }
        await evaluateRestartWatch(current);
      }
    } catch (cause) {
      if (currentCtrl.signal.aborted) return;
      failures.value += 1;
      error.value = waitingForAdmission()
        ? '平台正在切换，正在重新连接…'
        : cause instanceof Error ? cause.message : '系统更新状态暂不可用';
    } finally {
      if (statusController === currentCtrl) statusController = undefined;
      loading.value = false;
      // 关窗后后台任务全部收口时主动释放 SSE 长连接，避免长期占用宿主并发订阅名额。
      if (dialogCount === 0 && !hasBackgroundActivity()) {
        disconnectEvents();
      }
      schedulePoll();
    }
  }

  /**
   * 登记即将执行的切换/回退操作，冻结当前进程实例标识供自动重载安全核对。
   * @param action 操作类型。
   * @param operationId 冻结操作 UUID。
   * @param targetRelease 目标发行 ID。
   * @param targetLabel 可读目标版本号。
   * @return 无。
   */
  function trackSubmittedOperation(
    action: 'prepare' | 'install' | 'rollback' | 'recover',
    operationId: string,
    targetRelease: string,
    targetLabel: string,
  ): void {
    followed.value = operationId;
    if (action === 'install' || action === 'rollback') {
      restartWatch.value = {
        operationId,
        targetRelease,
        targetLabel,
        previousInstanceId: instanceId.value,
      };
    } else {
      restartWatch.value = null;
    }
  }

  /** 弹窗挂载时接入共享状态：复用已有缓存零白屏闪烁，并按需开启 SSE。@return 会话签发是否成功。 */
  async function attachDialog(): Promise<boolean> {
    dialogCount += 1;
    if (status.value) loading.value = false;
    try {
      await api.openRuntime();
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : '连接更新服务失败';
      loading.value = false;
      return false;
    }
    void probeInstance();
    await refresh(true);
    return true;
  }

  /** 弹窗关闭时解除订阅：若无活跃后台更新则停止轮询与 SSE；有活跃更新则维持后台跟踪。@return 无。 */
  function detachDialog(): void {
    dialogCount = Math.max(0, dialogCount - 1);
    if (dialogCount > 0) return;
    catalogController?.abort();
    receiptController?.abort();
    if (!hasBackgroundActivity()) {
      clearTimeout(pollTimer);
      pollTimer = undefined;
      statusController?.abort();
      disconnectEvents();
    } else {
      schedulePoll();
    }
  }

  /**
   * 外壳（Dashboard）挂载时同步初始摘要状态，保持原自动检查与 theme-preview 零写请求契约。
   * @param nextStatus 首页已拉取的系统更新状态。
   * @param nextCatalog 首页已拉取的受信目录。
   * @return 无。
   */
  function syncFromShell(nextStatus: SystemUpdateStatus, nextCatalog: SystemUpdateCatalog | null): void {
    status.value = nextStatus;
    if (nextCatalog) catalog.value = nextCatalog;
    loading.value = false;
    if (nextStatus.installed && nextStatus.operation && nextStatus.busy) {
      followed.value = nextStatus.operation.operation_id;
    }
  }

  /** 退出登录或外壳卸载时彻底停止所有定时器、请求与 SSE 连接并清空会话态。@return 无。 */
  function stopAll(): void {
    dialogCount = 0;
    clearTimeout(pollTimer);
    clearTimeout(sseReconnectTimer);
    clearTimeout(reloadTimer);
    pollTimer = undefined;
    sseReconnectTimer = undefined;
    reloadTimer = undefined;
    statusController?.abort();
    catalogController?.abort();
    receiptController?.abort();
    versionController?.abort();
    disconnectEvents();
    restartWatch.value = null;
    autoReloading.value = false;
    autoReloadMessage.value = '';
    followed.value = '';
    dismissedPrepared.value = '';
    sseEvents.value = [];
    lastEventId = 0;
    lastEventStreamId = null;
    sseUnsupported.value = false;
    streamState.value = 'idle';
    status.value = null;
    catalog.value = null;
    loading.value = true;
    error.value = '';
    catalogError.value = '';
    failures.value = 0;
    previousWaitingForAdmission = false;
    previousRevision = undefined;
    previousPhase = undefined;
    previousRelease = undefined;
  }

  /** 结束操作结局展示回到概览，并解除当前跟踪态。@return 无。 */
  function finishOutcome(): void {
    if (progress.value?.phase === 'prepared') dismissedPrepared.value = progress.value.operation_id;
    followed.value = '';
    restartWatch.value = null;
    autoReloading.value = false;
  }

  return {
    status,
    catalog,
    error,
    catalogError,
    loading,
    checking,
    failures,
    followed,
    dismissedPrepared,
    receipts,
    receiptAfter,
    receiptError,
    instanceId,
    probeVersion,
    streamState,
    sseUnsupported,
    terminalLogs,
    progress,
    latestRelease,
    updateAvailable,
    rollout,
    rolloutActive,
    nodePrefetchActive,
    preparedCandidate,
    cutoverLocked,
    sidebarBadge,
    restartWatch,
    autoReloading,
    autoReloadMessage,
    waitingForAdmission,
    probeInstance,
    connectEvents,
    disconnectEvents,
    refreshCatalog,
    loadReceipts,
    refresh,
    trackSubmittedOperation,
    attachDialog,
    detachDialog,
    syncFromShell,
    stopAll,
    finishOutcome,
  };
});
