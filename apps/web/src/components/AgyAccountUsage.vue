<script setup lang="ts">
import { computed } from 'vue';
import { ArrowRight, ChevronRight } from '@/components/ui/icon';
import type { Account } from '../api';
import { agyModelGroups } from '../lib/scheduling';
import AgyQuotaRow from './AgyQuotaRow.vue';

const props = defineProps<{ account: Account; expanded?: boolean; refreshing?: boolean; refreshError?: string }>();
const quota = computed(() => props.account.usage_data?.platform_quota);
const observedGroups = computed(() => quota.value?.groups?.items ?? []);
const models = computed(() => quota.value?.models?.items ?? []);
const gateway = computed(() => props.account.agy_group_request_usage);
const periods = [
  { period: '5h', label: '5 小时', stats: 'five_hour', limit: 'five_hour_usage_limit_percent' },
  { period: 'weekly', label: '每周', stats: 'seven_day', limit: 'seven_day_usage_limit_percent' },
] as const;

/** 桶 ID 优先于旧组名，读数缺失时仍可显示相应的滚动账本。 */
const groups = computed(() => agyModelGroups.flatMap(group => {
  const nativeWindows = observedGroups.value.flatMap(item => item.windows);
  const legacyWindows = observedGroups.value.filter(item => item.name === group.quotaLabel).flatMap(item => item.windows);
  const usage = gateway.value?.[group.key];
  const windows = periods.map(({ period, label, stats, limit }) => ({
    period,
    label,
    reading: nativeWindows.find(window => window.period === period && window.id === `${group.bucket}-${period}`)
      ?? legacyWindows.find(window => window.period === period
        && !agyModelGroups.some(candidate => window.id === `${candidate.bucket}-${period}`)),
    stats: usage?.[stats],
    limitPercent: props.account[limit],
  }));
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
      <p v-if="refreshing" class="agy-quota-note" role="status">正在刷新额度</p>
      <p v-else-if="refreshError" class="agy-quota-note" role="status">{{ refreshError }}</p>
      <p v-else-if="!quota">未刷新</p>
      <p v-else-if="!observedGroups.length && !models.length">{{ quota.status === 'unavailable' ? '读取失败' : '未提供额度' }}</p>
      <p v-else-if="quota.status === 'unavailable'" class="agy-quota-note">刷新失败 · 显示上次读数</p>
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
              :stats-title-prefix="group.shortLabel" :limit-percent="window.limitPercent" />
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
