<template>
  <StellaGlassCard title="供应商" padding="lg">
    <StellaSkeleton v-if="loading && !snapshot" :rows="3" />
    <StellaInlineError v-else-if="error" :error="error" :retry="load" />
    <StellaEmpty v-else-if="snapshot && snapshot.total === 0" size="sm" title="还没有添加供应商" />
    <StellaStatusLight
      v-else-if="snapshot && snapshot.active === undefined"
      status="unknown"
      label="使用中的供应商未知"
      detail="后端还没有标出使用中的供应商（N1）"
    />
    <StellaEmpty
      v-else-if="snapshot && snapshot.active === null"
      size="sm"
      title="没有使用中的供应商"
      description="选一个供应商设为使用中。"
    />
    <div v-else-if="provider" class="provider-card">
      <!-- F-V3：名称一行、模型一行，不再用两行一项的键值表 -->
      <p class="provider-card__name">{{ provider.name }}</p>
      <p class="provider-card__model">{{ provider.selected_model || '未选择模型' }}</p>
      <StellaStatusLight :status="test.status" :label="test.label" :detail="test.detail" />
    </div>

    <template #actions>
      <RouteButton to="/providers" size="sm" unavailable-text="供应商中心还没有开放">管理</RouteButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton,
  StellaStatusLight,
} from '@/components/ui'
import { ERROR_CODE_COPY } from '@/api/errors'
import { requestFailure, type RequestFailure } from '@/api/response'
import { settingsService, type ActiveProviderSnapshot } from '@/api/settings'
import { providerStatusTest } from '@/utils/providers'
import { formatProjectDateTime } from '@/utils/time'
import RouteButton from './RouteButton.vue'

const snapshot = ref<ActiveProviderSnapshot | null>(null)
const error = ref<RequestFailure | null>(null)
const loading = ref(false)

const provider = computed(() => snapshot.value?.active ?? null)

const test = computed<{ status: 'ok' | 'error' | 'unknown'; label: string; detail: string }>(() => {
  // G11：优先生成测试，没有时显示连接测试（D10）
  const last = providerStatusTest(provider.value)
  if (!last) return { status: 'unknown', label: '还没有测试过', detail: '' }
  const tested = new Date(last.tested_at)
  const when = Number.isNaN(tested.getTime()) ? '' : formatProjectDateTime(tested, {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false
  })
  const kind = last.mode === 'generation' ? '生成' : '连接'
  if (last.ok) {
    const latency = last.latency_ms === null ? '' : ` · ${formatLatency(last.latency_ms)}`
    return { status: 'ok', label: `${kind}正常${latency}`, detail: when }
  }
  // 未登记的 code 原样显示，不猜原因
  const reason = last.error_code ? ERROR_CODE_COPY[last.error_code]?.message ?? last.error_code : ''
  return { status: 'error', label: `${kind}测试失败`, detail: [reason, when].filter(Boolean).join(' · ') }
})

function formatLatency(ms: number) {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`
}

async function load() {
  loading.value = true
  try {
    snapshot.value = await settingsService.getActiveProvider()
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
.provider-card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.provider-card__name {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.provider-card__model {
  margin: 0 0 var(--spacing-xs);
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
