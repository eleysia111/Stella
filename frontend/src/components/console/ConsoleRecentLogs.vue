<template>
  <StellaGlassCard title="最近操作" padding="lg">
    <StellaSkeleton v-if="loading && !page" :rows="5" />
    <StellaInlineError v-else-if="error" :error="error" :retry="load" />
    <template v-else-if="page">
      <StellaEmpty v-if="!page.items.length && !page.rejected" size="sm" title="还没有日志" />
      <ul v-else class="recent-logs">
        <li v-for="row in rows" :key="row.key" class="recent-logs__row" :class="{ 'is-error': row.isError }">
          <time class="recent-logs__time" :datetime="row.occurredAt">{{ row.time }}</time>
          <StellaBadge v-if="row.status" :status="row.status" :text="row.badge" />
          <StellaBadge v-else tone="neutral" :text="row.badge" />
          <span class="recent-logs__source">{{ row.source }}</span>
          <span class="recent-logs__message" :title="row.message">{{ row.message }}</span>
        </li>
      </ul>
      <p v-if="page.rejected" class="recent-logs__note">
        有 {{ page.rejected }} 条日志的格式不符合契约，没有显示。
      </p>
    </template>

    <template #actions>
      <StellaButton variant="assist" size="sm" @click="router.push('/diagnostics')">查看全部</StellaButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton
} from '@/components/ui'
import { describeLogEntry, diagnosticsService, type LogPage } from '@/api/diagnostics'
import { requestFailure, type RequestFailure } from '@/api/response'
import { formatProjectDateTime } from '@/utils/time'

const LIMIT = 5

const router = useRouter()
const page = ref<LogPage | null>(null)
const error = ref<RequestFailure | null>(null)
const loading = ref(false)

function timeOf(value: string) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return formatProjectDateTime(date, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

const rows = computed(() =>
  (page.value?.items ?? []).map(entry => {
    const view = describeLogEntry(entry)
    return {
      key: `${entry.stream}-${entry.id}`,
      occurredAt: entry.occurred_at,
      time: timeOf(entry.occurred_at),
      badge: view.badge,
      status: view.tone,
      source: view.source,
      message: view.message,
      isError: view.isError
    }
  })
)

async function load() {
  loading.value = true
  try {
    page.value = await diagnosticsService.listRecentLogs(LIMIT)
    error.value = null
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    loading.value = false
  }
}

onMounted(load)

defineExpose({ load })
</script>

<style scoped>
.recent-logs {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
}

.recent-logs__row {
  display: grid;
  grid-template-columns: auto auto 96px minmax(0, 1fr);
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
  border-left: 2px solid transparent;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}

.recent-logs__row + .recent-logs__row {
  border-top: 1px solid var(--glass-border);
}

/* 错误行只加左侧竖条，不做整行红底（规划 §5.8） */
.recent-logs__row.is-error {
  border-left-color: var(--color-error);
}

.recent-logs__time {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.recent-logs__source {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.recent-logs__message {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  color: var(--color-text-secondary);
}

.recent-logs__note {
  margin: var(--spacing-md) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
