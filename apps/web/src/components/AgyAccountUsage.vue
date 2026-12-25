<script setup lang="ts">
import { computed } from 'vue';
import { AlertCircle, ArrowRight, ChevronRight, Copy } from '@/components/ui/icon';
import { NoticeStrip } from '@/components/ui/notice-strip';
import type { Account, UsageAnchorWindowKey } from '../api';
import { useToast } from '../composables/useToast';
import { agyModelGroups } from '../lib/scheduling';
import AgyQuotaRow from './AgyQuotaRow.vue';

const AGY_ELIGIBILITY_ERROR_MESSAGE = 'AGY 账号需要完成 Google 资格验证';
const AGY_INELIGIBLE_ERROR_MESSAGE = 'AGY 账号无 Antigravity 使用资格';
const AGY_TOS_DISABLED_ERROR_MESSAGE = 'AGY 账号违反 Google 服务条款已被停用';
const AGY_KNOWN_ELIGIBILITY_MESSAGES = new Set([
  AGY_ELIGIBILITY_ERROR_MESSAGE,
  AGY_INELIGIBLE_ERROR_MESSAGE,
  AGY_TOS_DISABLED_ERROR_MESSAGE,
]);
const AGY_VALIDATION_URL_PREFIX = 'https://accounts.google.com/';

const props = defineProps<{
  account: Account;
  expanded?: boolean;
  refreshing?: boolean;
  refreshError?: string;
  reanchoringWindow?: UsageAnchorWindowKey | null;
}>();
const emit = defineEmits<{ (e: 'reanchor', window: UsageAnchorWindowKey): void }>();
const { show: toast } = useToast();
const quota = computed(() => props.account.usage_data?.platform_quota);
const observedGroups = computed(() => quota.value?.groups?.items ?? []);
const models = computed(() => quota.value?.models?.items ?? []);
const gateway = computed(() => props.account.agy_group_request_usage);

/**
 * 兜底校验后端持久化的 Google 账号验证链接，严禁渲染非白名单域或危险协议。
 * @param raw 后端返回的候选验证链接。
 * @return 校验通过的完整链接；不合规时返回 null。
 */
function safeAgyValidationUrl(raw?: string | null): string | null {
  const value = raw?.trim();
  if (
    !value ||
    !value.startsWith(AGY_VALIDATION_URL_PREFIX) ||
    value.length <= AGY_VALIDATION_URL_PREFIX.length ||
    value.length > 2048 ||
    /[\s"'<>\\\u0000-\u001f\u007f]/.test(value)
  ) {
    return null;
  }
  try {
    const parsed = new URL(value);
    if (
      parsed.protocol !== 'https:' ||
      parsed.hostname !== 'accounts.google.com' ||
      parsed.port !== '' ||
      parsed.username !== '' ||
      parsed.password !== ''
    ) {
      return null;
    }
  } catch {
    return null;
  }
  return value;
}

const eligibilityError = computed(() => {
  const value = quota.value?.eligibility_error?.trim();
  if (!value) return '';
  return AGY_KNOWN_ELIGIBILITY_MESSAGES.has(value) ? value : AGY_ELIGIBILITY_ERROR_MESSAGE;
});
const eligibilityTone = computed<'danger' | 'warning'>(() =>
  eligibilityError.value === AGY_TOS_DISABLED_ERROR_MESSAGE
  || eligibilityError.value === AGY_INELIGIBLE_ERROR_MESSAGE
    ? 'danger'
    : 'warning',
);
const validationUrl = computed(() => safeAgyValidationUrl(quota.value?.validation_url));

/**
 * 复制 Google 账号验证链接，兼容非安全上下文与弹窗焦点域限制。
 * @param event 按钮点击事件。
 * @return 复制完成。
 */
async function copyValidationUrl(event: MouseEvent): Promise<void> {
  const url = validationUrl.value;
  if (!url) return;
  const trigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : null;
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(url);
      toast('已复制验证链接', 'success');
      return;
    } catch {
      // 权限拒绝时继续使用当前点击允许的降级选中复制。
    }
  }
  // 弹窗内 Reka 会限制焦点域，临时输入框须挂入当前弹窗或 body 以确保选中复制生效。
  const host = trigger?.closest('[role="dialog"]') ?? document.activeElement?.closest('[role="dialog"]') ?? document.body;
  const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const selection = window.getSelection();
  const ranges = selection
    ? Array.from({ length: selection.rangeCount }, (_, index) => selection.getRangeAt(index).cloneRange())
    : [];
  const textarea = document.createElement('textarea');
  let copied = false;
  try {
    textarea.value = url;
    textarea.readOnly = true;
    textarea.tabIndex = -1;
    textarea.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
    if (host.isConnected) {
      host.appendChild(textarea);
      textarea.focus({ preventScroll: true });
      textarea.select();
      textarea.setSelectionRange(0, url.length);
      copied = document.execCommand('copy');
    }
  } catch {
    copied = false;
  } finally {
    textarea.remove();
    if (focused?.isConnected) focused.focus({ preventScroll: true });
    if (selection) {
      selection.removeAllRanges();
      for (const range of ranges) selection.addRange(range);
    }
  }
  toast(copied ? '已复制验证链接' : '复制失败，请直接打开验证链接', copied ? 'success' : 'error');
}
const periods = [
  { period: '5h', label: '5 小时', stats: 'five_hour', limit: 'five_hour_usage_limit_percent' },
  { period: 'weekly', label: '每周', stats: 'seven_day', limit: 'seven_day_usage_limit_percent' },
] as const;

/** 桶 ID 优先于旧组名，读数缺失时仍可显示相应的滚动账本。 */
const groups = computed(() => agyModelGroups.flatMap(group => {
  const nativeWindows = observedGroups.value.flatMap(item => item.windows);
  const legacyWindows = observedGroups.value.filter(item => item.name === group.quotaLabel).flatMap(item => item.windows);
  const usage = gateway.value?.[group.key];
  const windows = periods.map(({ period, label, stats, limit }) => {
    const reading = nativeWindows.find(window => window.period === period && window.id === `${group.bucket}-${period}`)
      ?? legacyWindows.find(window => window.period === period
        && !agyModelGroups.some(candidate => window.id === `${candidate.bucket}-${period}`));
    const windowStats = usage?.[stats];
    const windowKey = `${group.bucket}-${period}` as UsageAnchorWindowKey;
    const hasEffectiveReading = reading != null && (reading.remaining_fraction != null || reading.remaining_amount === 0);
    const canReanchor = Boolean(
      windowStats?.basis === 'quota'
      && Date.parse(windowStats.ends_at) > Date.now()
      && hasEffectiveReading,
    );
    return {
      period,
      label,
      windowKey,
      reading,
      stats: windowStats,
      limitPercent: props.account[limit],
      canReanchor,
    };
  });
  return usage || windows.some(window => window.reading) ? [{ ...group, windows }] : [];
}));

function formatObservedTime(observed?: number | null): string {
  if (!observed || observed <= 0) return '';
  const time = new Date(observed);
  if (!Number.isFinite(time.getTime())) return '';
  const now = new Date();
  const sameDay = time.getFullYear() === now.getFullYear()
    && time.getMonth() === now.getMonth()
    && time.getDate() === now.getDate();
  return sameDay
    ? time.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
    : time.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}

const quotaObservedTimeLabel = computed(() => {
  const formatted = formatObservedTime(quota.value?.groups?.observed_at_ms ?? quota.value?.models?.observed_at_ms);
  return formatted ? `${formatted} 更新` : '';
});

const staleGroupsTimeLabel = computed(() => formatObservedTime(quota.value?.groups?.observed_at_ms));
const staleModelsTimeLabel = computed(() => formatObservedTime(quota.value?.models?.observed_at_ms));

const recordedSince = computed(() => {
  const start = gateway.value?.recorded_since;
  if (!start) return '';
  const date = new Date(start);
  return Number.isFinite(date.getTime()) ? date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' }) : '';
});
</script>

<template>
  <section class="agy-account-usage" aria-label="反重力用量">
    <header>
      <h3>平台额度</h3>
      <small v-if="quotaObservedTimeLabel">{{ quotaObservedTimeLabel }}</small>
      <router-link :to="{name:'requests',query:{account:String(account.id)}}">请求记录<ArrowRight :size="12" /></router-link>
    </header>
    <p v-if="recordedSince" class="usage-record-start">网关记录始于 {{ recordedSince }}</p>
    <p v-else-if="!gateway" class="usage-record-start">统计待更新</p>
    <div class="agy-usage-section agy-platform-quota">
      <NoticeStrip
        v-if="eligibilityError"
        :tone="eligibilityTone"
        role="alert"
        class="account-strip-text agy-eligibility-notice"
        data-agy-eligibility-notice
      >
        <div class="agy-eligibility-content">
          <span class="agy-eligibility-title"><AlertCircle :size="14" /><span>{{ eligibilityError }}</span></span>
          <div v-if="validationUrl" class="agy-eligibility-actions">
            <a
              class="account-strip-link agy-validation-link"
              :href="validationUrl"
              target="_blank"
              rel="noopener noreferrer"
              data-agy-validation-link
            >前往 Google 验证</a>
            <button
              type="button"
              class="account-strip-link agy-validation-copy"
              data-agy-validation-copy
              @click="copyValidationUrl($event)"
            ><Copy :size="13" />复制验证链接</button>
          </div>
        </div>
      </NoticeStrip>
      <p v-if="refreshing" class="agy-quota-note" role="status">正在刷新额度</p>
      <p v-else-if="refreshError && !(eligibilityError && refreshError.includes(eligibilityError))" class="agy-quota-note" role="status">{{ refreshError }}</p>
      <p v-else-if="!quota">未刷新</p>
      <p v-else-if="!observedGroups.length && !models.length && !eligibilityError">{{ quota.status === 'unavailable' ? '读取失败' : '未提供额度' }}</p>
      <p v-else-if="quota.status === 'unavailable' && !eligibilityError" class="agy-quota-note">刷新失败 · 显示上次读数</p>
      <p v-else-if="quota.groups && quota.groups.observed_at_ms < quota.checked_at_ms" class="agy-quota-note">共享额度为上次读数<template v-if="staleGroupsTimeLabel">（{{ staleGroupsTimeLabel }}）</template></p>
      <p v-else-if="!observedGroups.length && models.length">
        共享额度未提供<template v-if="!expanded"> · {{ models.length }} 个模型有读数</template>
      </p>
      <div v-if="groups.length" class="agy-quota-groups">
        <section v-for="group in groups" :key="group.key" class="agy-quota-group" :aria-label="group.quotaLabel">
          <h4>{{ group.quotaLabel }}</h4>
          <ul class="agy-quota-windows">
            <AgyQuotaRow v-for="window in group.windows" :key="window.period" :reading="window.reading"
              :label="window.label" :stats="window.stats" :stats-label="window.label"
              :stats-title-prefix="group.shortLabel" :limit-percent="window.limitPercent"
              :can-reanchor="window.canReanchor" :reanchoring="reanchoringWindow === window.windowKey"
              :reanchor-disabled="Boolean(reanchoringWindow)"
              @reanchor="emit('reanchor', window.windowKey)" />
          </ul>
        </section>
      </div>
      <details v-if="expanded && models.length" class="account-capability-details" :open="!observedGroups.length">
        <summary>按模型查看（{{ models.length }}）<ChevronRight :size="14" /></summary>
        <p v-if="quota?.models && quota.models.observed_at_ms < quota.checked_at_ms" class="agy-quota-note">上次读数<template v-if="staleModelsTimeLabel">（{{ staleModelsTimeLabel }}）</template></p>
        <ul class="agy-quota-windows agy-model-quotas">
          <AgyQuotaRow v-for="model in models" :key="model.model" :reading="model" :label="model.model" />
        </ul>
      </details>
    </div>
  </section>
</template>
