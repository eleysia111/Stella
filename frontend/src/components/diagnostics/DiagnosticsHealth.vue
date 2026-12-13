<template>
  <StellaGlassCard padding="lg">
    <template #header>
      <div class="health__header">
        <div>
          <h3 class="health__title">健康</h3>
          <p class="health__hint">{{ summaryText }}</p>
        </div>
        <StellaButton variant="assist" :loading="systemStore.healthLoading" @click="systemStore.checkHealth">重新检查</StellaButton>
      </div>
    </template>

    <StellaSkeleton v-if="!systemStore.health && !systemStore.healthError" :rows="5" />
    <StellaInlineError v-else-if="systemStore.healthError" :error="systemStore.healthError" :retry="systemStore.checkHealth" />
    <ul v-else class="health__list">
      <li v-for="row in rows" :key="row.key" class="health__row">
        <StellaStatusLight :status="row.status" :label="row.label" />
        <p class="health__message">{{ row.message }}</p>
        <time v-if="row.checkedAt" class="health__time" :datetime="row.checkedAtRaw">检查于 {{ row.checkedAt }}</time>
        <span v-else class="health__time">没有检查时间</span>
      </li>
    </ul>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { StellaButton, StellaGlassCard, StellaInlineError, StellaSkeleton, StellaStatusLight } from '@/components/ui'
import { HEALTH_KEYS, HEALTH_LABELS, HEALTH_STATUS_TEXT } from '@/api/status'
import { useSystemStore } from '@/stores/system'
import { formatProjectDateTime } from '@/utils/time'

const systemStore = useSystemStore()

function formatChecked(value: string | null) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : formatProjectDateTime(date)
}

const rows = computed(() =>
  HEALTH_KEYS.map(key => {
    const item = systemStore.health?.[key]
    if (!item) {
      return {
        key, status: 'unknown' as const, label: `${HEALTH_LABELS[key]} · 未提供`,
        message: '后端没有返回这一项', checkedAt: '', checkedAtRaw: ''
      }
    }
    return {
      key,
      status: item.status,
      label: `${HEALTH_LABELS[key]} · ${HEALTH_STATUS_TEXT[item.status]}`,
      message: item.message || '后端没有给出说明',
      checkedAt: formatChecked(item.checked_at),
      checkedAtRaw: item.checked_at ?? ''
    }
  })
)

const summaryText = computed(() => {
  const updated = systemStore.lastUpdateTime ? `，读取于 ${formatProjectDateTime(systemStore.lastUpdateTime)}` : ''
  return `${systemStore.healthSummary.label}${updated}。「未启用」的项不计入汇总。`
})

onMounted(() => {
  void systemStore.checkHealth()
})
</script>

<style scoped>
.health__header {
  flex: 1;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-lg);
}

.health__title {
  margin: 0;
  font-size: var(--font-size-h4);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.health__hint {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.health__list {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
}

.health__row {
  display: grid;
  grid-template-columns: 200px minmax(0, 1fr) auto;
  align-items: center;
  gap: var(--spacing-lg);
  padding: var(--spacing-md) 0;
}

.health__row + .health__row {
  border-top: 1px solid var(--glass-border);
}

.health__message {
  margin: 0;
  color: var(--color-text-secondary);
}

.health__time {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
