<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import type { ProxyRoute } from '../../api';
import ProxyPicker from '../ProxyPicker.vue';
import { nodeApi, type ExecutionNode, type NodeProxySelectionSnapshot, type NodeProxySummary } from './nodeApi';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from '../ui/dialog';
import { Button } from '../ui/button';
import { Globe, RefreshCw, AlertCircle } from '../ui/icon';

const props = defineProps<{ node: ExecutionNode }>();
const emit = defineEmits<{ close: []; saved: [selection: NodeProxySelectionSnapshot] }>();
const snapshot = ref<NodeProxySelectionSnapshot>();
const choice = ref<ProxyRoute | null | undefined>();
const loading = ref(true);
const saving = ref(false);
const error = ref('');
let alive = true;
let generation = 0;
let request: AbortController | undefined;

const currentLabel = computed(() => snapshot.value?.current.name || (snapshot.value?.current.kind === 'direct' ? '直连' : '未知线路'));
const candidate = computed<NodeProxySummary | undefined>(() => choice.value === undefined
  ? snapshot.value?.current
  : choice.value === null
    ? { kind: 'direct', name: '直连', public_url: '', status: 'unknown', observation: null }
    : { ...choice.value, kind: 'directory' });
const changed = computed(() => choice.value !== undefined && (choice.value === null
  ? snapshot.value?.current.kind !== 'direct'
  : snapshot.value?.current.kind !== 'directory' || snapshot.value.current.id !== choice.value.id || snapshot.value.current.revision !== choice.value.revision));
const expired = computed(() => !!candidate.value?.expires_at && Date.parse(candidate.value.expires_at) <= Date.now());

/**
 * 重新读取节点代理快照，丢弃过期选值并同步最新乐观锁版本。
 * @return 读取完成。
 */
async function load(): Promise<void> {
  if (saving.value) return;
  request?.abort();
  request = new AbortController();
  const current = ++generation;
  loading.value = true;
  error.value = '';
  try {
    const value = await nodeApi.proxySelection(props.node.id, request.signal);
    if (alive && current === generation) {
      snapshot.value = value;
      choice.value = undefined;
    }
  } catch (cause) {
    if (alive && current === generation && (cause as Error).name !== 'AbortError') {
      error.value = (cause as Error).message;
    }
  } finally {
    if (alive && current === generation) loading.value = false;
  }
}

/**
 * 携带打开时读取的 selection_revision 保存代理切换；失败保留候选以便管理员核对或刷新重试。
 * @return 保存完成。
 */
async function save(): Promise<void> {
  if (!snapshot.value || choice.value === undefined || !changed.value || saving.value || loading.value) return;
  const current = ++generation;
  request?.abort();
  request = new AbortController();
  saving.value = true;
  error.value = '';
  try {
    const selected = choice.value;
    // 直连不传 proxy_revision，仅传 proxy_id: null，与后端合同对齐。
    const body = {
      selection_revision: snapshot.value.selection_revision,
      proxy_id: selected?.id ?? null,
      ...(selected ? { proxy_revision: selected.revision } : {}),
    };
    const value = await nodeApi.saveProxySelection(props.node.id, body, request.signal);
    if (alive && current === generation) emit('saved', value);
  } catch (cause) {
    if (alive && current === generation && (cause as Error).name !== 'AbortError') {
      error.value = (cause as Error).message;
    }
  } finally {
    if (alive && current === generation) saving.value = false;
  }
}

/**
 * 保存提交期间禁止关闭弹窗，避免中断回执确认。
 * @return 无。
 */
function close(): void {
  if (!saving.value) emit('close');
}

onMounted(load);
onUnmounted(() => {
  alive = false;
  generation++;
  request?.abort();
});
</script>

<template>
  <Dialog open @update:open="value => { if (!value) close(); }">
    <DialogContent class="node-proxy-dialog" :show-close-button="!saving" @escape-key-down="event => { if (saving) event.preventDefault(); }" @interact-outside="event => { if (saving) event.preventDefault(); }">
      <DialogHeader>
        <DialogTitle>切换代理线路 · {{ snapshot?.name || node.name }}</DialogTitle>
        <DialogDescription>切换后将关闭当前节点旧 SSH 连接并按新线路重连，不影响远端运行中账号容器。</DialogDescription>
      </DialogHeader>
      <div class="node-proxy-body" :aria-busy="loading || saving">
        <p v-if="loading" class="node-proxy-loading" role="status"><RefreshCw :size="18" class="fui-spinning" />正在读取当前线路…</p>
        <template v-else-if="snapshot">
          <p class="node-proxy-current">当前线路 <strong>{{ currentLabel }}</strong></p>
          <ProxyPicker v-model="choice" :current-label="currentLabel" :disabled="saving" help="搜索代理管理中的线路，或选择直连" />
          <section v-if="candidate" class="node-proxy-summary" aria-label="所选代理详情">
            <header>
              <Globe :size="20" />
              <strong>{{ candidate.name || (candidate.kind === 'direct' ? '直连' : '未知线路') }}</strong>
              <span :data-status="candidate.kind === 'direct' ? 'direct' : candidate.status">{{ candidate.kind === 'direct' ? '直连' : candidate.status === 'ready' ? '可用' : candidate.status === 'failed' ? '检测失败' : '待检测' }}</span>
            </header>
            <code>{{ candidate.public_url || (candidate.kind === 'direct' ? '使用直接网络连接' : '线路配置待核对') }}</code>
            <div v-if="candidate.observation" class="node-proxy-observation">
              <span>{{ candidate.observation.country || candidate.observation.country_code || '地区未知' }}<small>{{ candidate.observation.ip }}</small></span>
              <strong>{{ candidate.observation.latency_ms }}<small> ms</small></strong>
            </div>
            <p v-if="candidate.observation">{{ candidate.status === 'ready' ? '最近检测' : '上次成功结果' }} · {{ new Date(candidate.observation.observed_at).toLocaleString('zh-CN') }}</p>
            <p v-else-if="candidate.kind === 'direct'">SSH 将直接连接节点主机，不经过代理服务器</p>
            <p v-else>出口 IP、地区与延迟尚未观测<span v-if="candidate.checked_at"> · 最近检测 {{ new Date(candidate.checked_at).toLocaleString('zh-CN') }}</span></p>
            <p v-if="candidate.kind === 'directory'" class="node-proxy-expiry" :class="{ expired }">{{ candidate.expires_at ? (expired ? '已过期 · ' : '到期时间 · ') + new Date(candidate.expires_at).toLocaleString('zh-CN') : '未设置到期时间' }}</p>
          </section>
        </template>
        <div v-if="error" class="node-proxy-error" role="alert">
          <AlertCircle :size="18" />
          <span>{{ error }}</span>
          <Button variant="outline" size="sm" :disabled="saving" @click="load">重新读取</Button>
        </div>
      </div>
      <footer class="fui-confirm-footer">
        <Button variant="outline" :disabled="saving" @click="close">取消</Button>
        <Button :disabled="loading || saving || !snapshot || !changed" @click="save">{{ saving ? '正在保存…' : '保存并切换' }}</Button>
      </footer>
    </DialogContent>
  </Dialog>
</template>

<style>
.node-proxy-dialog[data-slot=dialog-content]{width:min(600px,calc(100vw - 32px));max-width:none;max-height:calc(100dvh - 32px);padding:0;gap:0;border-radius:var(--ui-radius-card);display:flex;flex-direction:column;background:var(--ui-color-surface);overflow:hidden}
.node-proxy-dialog>[data-slot=dialog-header]{padding:24px 28px;border-bottom:1px solid var(--ui-color-line);text-align:left;gap:8px}.node-proxy-dialog [data-slot=dialog-title]{font-size:calc(var(--ui-font-size-card) + 2px);line-height:1.5;padding-right:24px;overflow-wrap:anywhere}.node-proxy-dialog [data-slot=dialog-description]{font-size:var(--ui-font-size-sm);line-height:1.7;color:var(--ui-color-text-3)}
.node-proxy-body{padding:24px 28px;min-height:0;overflow:auto;display:grid;gap:20px;font-size:var(--ui-font-size-md)}.node-proxy-current{color:var(--ui-color-text-4);display:flex;gap:12px;align-items:baseline;margin:0}.node-proxy-current strong{color:var(--ui-color-text-2);overflow-wrap:anywhere}
.node-proxy-summary{padding:18px;border:1px solid color-mix(in srgb, var(--ui-color-primary) 28%, var(--ui-color-surface));border-radius:var(--ui-radius-block);background:var(--ui-color-fill-subtle);min-width:0}.node-proxy-summary header{display:flex;gap:10px;align-items:center}.node-proxy-summary header strong{flex:1;min-width:0;overflow-wrap:anywhere;color:var(--ui-color-text-2)}.node-proxy-summary header>span{font-size:var(--ui-font-size-sm);color:var(--ui-color-success-text);white-space:nowrap}.node-proxy-summary>code{display:block;overflow-wrap:anywhere;margin:12px 0;font-size:var(--ui-font-size-sm);color:var(--ui-color-text-3)}.node-proxy-summary p{color:var(--ui-color-text-4);font-size:var(--ui-font-size-sm);margin:12px 0 0}.node-proxy-observation{display:flex;justify-content:space-between;gap:20px}.node-proxy-observation span>small{display:block;margin-top:4px}.node-proxy-observation small{font-size:var(--ui-font-size-sm);color:var(--ui-color-text-4)}
.node-proxy-summary header>span[data-status=failed],.node-proxy-summary .node-proxy-expiry.expired{color:var(--ui-color-danger-text)}.node-proxy-summary header>span[data-status=unknown],.node-proxy-summary header>span[data-status=direct]{color:var(--ui-color-text-4)}
.node-proxy-error{display:flex;align-items:flex-start;gap:8px;flex-wrap:wrap;color:var(--ui-color-danger-text);font-size:var(--ui-font-size-md);line-height:1.7}.node-proxy-error span{flex:1;min-width:150px;overflow-wrap:anywhere}.node-proxy-error svg{flex:none;margin-top:3px}.node-proxy-loading{display:flex;gap:10px;color:var(--ui-color-text-3);align-items:center;margin:0}
@media(max-width:600px){.node-proxy-body,.node-proxy-dialog>[data-slot=dialog-header]{padding:20px}}
</style>
