<template>
  <StellaGlassCard padding="lg">
    <template #header>
      <div class="self-check__header">
        <div>
          <h3 class="self-check__title">自检</h3>
          <p class="self-check__hint">只检查本机，不会请求模型供应商，也不会联网。检查哪些项以下方结果为准。</p>
        </div>
        <StellaButton variant="primary" :loading="running" @click="run">{{ result ? '重新运行' : '运行自检' }}</StellaButton>
      </div>
    </template>

    <StellaInlineError v-if="error" :error="error" :retry="run" />
    <StellaEmpty
      v-else-if="!result && !running"
      size="sm"
      title="还没有运行自检"
      description="点「运行自检」，几秒内出结果。"
    />
    <template v-else>
      <p v-if="result" class="self-check__meta">
        <StellaBadge v-if="result.localOnly" tone="neutral" text="仅检查本机" />
        <span>{{ summary }}</span>
        <span v-if="ranAt">· 运行于 {{ ranAt }}</span>
      </p>
      <StellaTable :data="rows" :columns="COLUMNS" :loading="running" row-key="key" empty-text="后端没有返回任何检查项">
        <template #cell-status="{ row }">
          <StellaStatusLight :status="lightOf(row.status)" :label="STATUS_TEXT[row.status as SelfCheckStatus]" />
        </template>
      </StellaTable>
      <p v-if="result?.rejected" class="self-check__note">
        有 {{ result.rejected }} 项检查结果的格式不符合契约，没有显示。
      </p>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaStatusLight,
  StellaTable,
  type StellaTableColumn
} from '@/components/ui'
import { diagnosticsService, type SelfCheckResult, type SelfCheckStatus } from '@/api/diagnostics'
import { requestFailure, type RequestFailure } from '@/api/response'
import { formatProjectDateTime } from '@/utils/time'

const COLUMNS: StellaTableColumn[] = [
  { prop: 'label', label: '检查项', width: 160 },
  { prop: 'status', label: '结果', width: 110 },
  { prop: 'message', label: '说明', minWidth: 220 },
  { prop: 'suggestion', label: '建议', minWidth: 220 }
]

const STATUS_TEXT: Record<SelfCheckStatus, string> = { ok: '通过', warn: '注意', error: '失败' }

const running = ref(false)
const result = ref<SelfCheckResult | null>(null)
const error = ref<RequestFailure | null>(null)

const lightOf = (status: unknown) => (status === 'ok' || status === 'warn' || status === 'error' ? status : 'unknown')

const rows = computed(() =>
  (result.value?.checks ?? []).map(check => ({ ...check, suggestion: check.suggestion ?? '—' }))
)

const summary = computed(() => {
  const checks = result.value?.checks ?? []
  const failed = checks.filter(check => check.status === 'error').length
  const warned = checks.filter(check => check.status === 'warn').length
  if (!checks.length) return '没有检查项'
  if (failed) return `${failed} 项失败，${warned} 项需要注意`
  if (warned) return `${warned} 项需要注意，其余通过`
  return `${checks.length} 项全部通过`
})

const ranAt = computed(() => {
  const value = result.value?.ranAt
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : formatProjectDateTime(date)
})

async function run() {
  running.value = true
  error.value = null
  try {
    result.value = await diagnosticsService.runSelfCheck()
  } catch (cause) {
    error.value = requestFailure(cause)
  } finally {
    running.value = false
  }
}
</script>

<style scoped>
.self-check__header {
  flex: 1;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-lg);
}

.self-check__title {
  margin: 0;
  font-size: var(--font-size-h4);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.self-check__hint,
.self-check__note {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.self-check__meta {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0 0 var(--spacing-md);
  color: var(--color-text-secondary);
}
</style>
