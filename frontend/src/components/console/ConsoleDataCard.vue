<template>
  <StellaGlassCard title="数据" padding="lg">
    <StellaInlineError v-if="systemStore.statsError && !systemStore.stats" :error="systemStore.statsError" :retry="systemStore.fetchStats" />
    <StellaSkeleton v-else-if="!systemStore.stats" :rows="2" />
    <template v-else>
      <!-- F-V3：三个数字横排成一条，每个只占一行数字加一行标签 -->
      <dl class="data-card__stats">
        <div v-for="stat in stats" :key="stat.label" class="data-card__stat">
          <dt class="data-card__label">{{ stat.label }}</dt>
          <dd class="data-card__value">{{ stat.value ?? '—' }}</dd>
        </div>
      </dl>
      <p class="data-card__backup">最近备份：{{ lastBackup ?? '—' }}</p>
    </template>

    <template #actions>
      <StellaButton size="sm" :loading="backingUp" @click="backup">立即备份</StellaButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton,
  feedback
} from '@/components/ui'
import { backupService } from '@/api/backup'
import { requestFailure } from '@/api/response'
import { useSystemStore } from '@/stores/system'
import { formatProjectDateTime } from '@/utils/time'

const systemStore = useSystemStore()
const backingUp = ref(false)

/** 最近备份来自 N5 的 last_backup_at：状态没读到时显示「—」，读到且为 null 才是「还没有备份」 */
const lastBackup = computed(() => {
  const state = systemStore.state
  if (!state) return null
  if (!state.last_backup_at) return '还没有备份'
  const date = new Date(state.last_backup_at)
  return Number.isNaN(date.getTime()) ? state.last_backup_at : formatProjectDateTime(date, {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false
  })
})

const stats = computed(() => [
  { label: '记忆', value: systemStore.stats?.totalMemories },
  { label: '联系人', value: systemStore.stats?.totalContacts },
  { label: '角色', value: systemStore.stats?.totalRoles }
])

async function backup() {
  backingUp.value = true
  try {
    await backupService.createBackup()
    feedback.success('备份已创建')
    await systemStore.fetchState()
  } catch (error) {
    const failure = requestFailure(error)
    feedback.error(`备份失败：${failure.message}`)
  } finally {
    backingUp.value = false
  }
}
</script>

<style scoped>
.data-card__stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--spacing-lg);
  margin: 0;
}

.data-card__stat {
  display: flex;
  flex-direction: column-reverse;
  gap: var(--spacing-xs);
  min-width: 0;
}

.data-card__value {
  margin: 0;
  font-size: var(--font-size-h3);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-tight);
  color: var(--color-text-primary);
  font-variant-numeric: tabular-nums;
}

.data-card__label {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.data-card__backup {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
