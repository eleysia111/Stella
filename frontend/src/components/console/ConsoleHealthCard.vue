<template>
  <StellaGlassCard title="系统健康" padding="lg">
    <StellaSkeleton v-if="!systemStore.health && !systemStore.healthError" :rows="5" />
    <StellaInlineError v-else-if="systemStore.healthError" :error="systemStore.healthError" :retry="systemStore.checkHealth" />
    <StellaEmpty v-else-if="!rows.length" size="sm" title="后端没有返回健康项" description="可以到诊断页重新检查。" />
    <ul v-else class="health-card__list">
      <li v-for="row in rows" :key="row.key" class="health-card__row">
        <StellaStatusLight :status="row.status" :label="row.label" :detail="row.message" />
        <span v-if="row.checkedAt" class="health-card__time">{{ row.checkedAt }}</span>
      </li>
    </ul>

    <template #actions>
      <StellaButton variant="text" size="sm" :loading="systemStore.healthLoading" @click="systemStore.checkHealth">重新检查</StellaButton>
      <StellaButton variant="assist" size="sm" @click="router.push('/diagnostics')">查看诊断</StellaButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { StellaButton, StellaEmpty, StellaGlassCard, StellaInlineError, StellaSkeleton, StellaStatusLight } from '@/components/ui'
import { HEALTH_KEYS, HEALTH_LABELS, HEALTH_STATUS_TEXT } from '@/api/status'
import { useSystemStore } from '@/stores/system'
import { formatProjectDateTime } from '@/utils/time'

const router = useRouter()
const systemStore = useSystemStore()


/** F-V3：后端没返回的项不显示，不留「未提供」占位；完整列表在诊断页 */
const rows = computed(() =>
  HEALTH_KEYS.flatMap(key => {
    const item = systemStore.health?.[key]
    if (!item) return []
    const checked = item.checked_at ? new Date(item.checked_at) : null
    return [{
      key,
      status: item.status,
      label: `${HEALTH_LABELS[key]} · ${HEALTH_STATUS_TEXT[item.status]}`,
      message: item.message,
      checkedAt: checked && !Number.isNaN(checked.getTime())
        ? formatProjectDateTime(checked, { hour: '2-digit', minute: '2-digit', hour12: false })
        : ''
    }]
  })
)
</script>

<style scoped>
.health-card__list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin: 0;
  padding: 0;
  list-style: none;
}

.health-card__row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.health-card__row :deep(.stella-status-light) {
  flex-wrap: wrap;
}

.health-card__time {
  flex-shrink: 0;
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
