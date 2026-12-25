<script lang="ts">
import type { AgyQuotaReading, WindowUsageStats } from '../api';

const percent = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1, style: 'percent' });
const amount = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1, notation: 'compact' });
const dateTime = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});

/** 解析上游重置时刻毫秒值；忽略 proto3/Go 零值（<= 1970-01-01T00:00:00Z）哨兵时间。@param resetAt 上游时刻。@return 有效毫秒值或空。 */
function parseResetMs(resetAt?: string | null): number | null {
  if (!resetAt) return null;
  const ms = Date.parse(resetAt);
  return Number.isFinite(ms) && ms > 0 ? ms : null;
}
</script>

<script setup lang="ts">
import { computed } from 'vue';
import { RotateCcw } from '@/components/ui/icon';
import { usageBarTone } from '../lib/subscription';
import UsageWindowStats from './UsageWindowStats.vue';

const props = defineProps<{
  label: string;
  reading?: AgyQuotaReading;
  stats?: WindowUsageStats | null;
  statsLabel?: string;
  statsTitlePrefix?: string;
  limitPercent?: number;
  canReanchor?: boolean;
  reanchoring?: boolean;
  reanchorDisabled?: boolean;
}>();
const emit = defineEmits<{ (e: 'reanchor'): void }>();
const resetMs = computed(() => parseResetMs(props.reading?.reset_at));
const expired = computed(() => resetMs.value != null && resetMs.value <= Date.now());
const used = computed(() => {
  if (props.reading?.remaining_fraction == null) return null;
  return expired.value ? 0 : 1 - props.reading.remaining_fraction;
});
const reset = computed(() => {
  if (resetMs.value == null) return '';
  return expired.value ? '已到重置时间' : `${dateTime.format(new Date(resetMs.value))} 重置`;
});
</script>

<template>
  <li class="agy-quota-window">
    <span class="agy-quota-label">{{ label }}<span v-if="limitPercent && limitPercent > 0" class="agy-quota-limit"> · 上限 {{ limitPercent }}%</span></span>
    <span v-if="expired" class="agy-quota-value">已重置 · 待刷新</span>
    <span v-else-if="reading?.remaining_fraction != null && used != null" class="agy-quota-value">
      已用 {{ percent.format(used) }} · <strong>剩余 {{ percent.format(reading.remaining_fraction) }}</strong>
    </span>
    <strong v-else-if="reading?.remaining_amount != null" class="agy-quota-value">剩余 {{ amount.format(reading.remaining_amount) }}</strong>
    <span v-else class="agy-quota-value">额度未知</span>
    <div v-if="used != null" class="usage-window-bar" aria-hidden="true">
      <i :data-tone="usageBarTone(used * 100)" :style="{width: used * 100 + '%'}" />
    </div>
    <UsageWindowStats v-if="stats !== undefined" :stats="stats" :label="statsLabel || label"
      :title-prefix="statsTitlePrefix" hide-empty-placeholder />
    <div v-if="reset || canReanchor" class="agy-quota-reset-row">
      <small v-if="reset" class="agy-quota-reset">{{ reset }}</small>
      <button
        v-if="canReanchor"
        type="button"
        class="usage-reanchor-btn"
        :disabled="reanchoring || reanchorDisabled"
        title="官方中途重置过额度？点此从当前快照重新起算本周期统计（不删除历史记录）"
        @click="emit('reanchor')"
      ><RotateCcw :size="12" />{{ reanchoring ? '处理中' : '重新起算' }}</button>
    </div>
  </li>
</template>
