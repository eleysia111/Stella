<template>
  <StellaGlassCard title="待处理" padding="lg">
    <p v-if="!reminders.length && !pending.length" class="pending-card__empty">没有待重启的修改。</p>
    <ul v-else class="pending-card">
      <li v-for="item in reminders" :key="`reminder-${item.key}`" class="pending-card__row">
        <StellaStatusLight status="warn" :label="item.title" :detail="item.description" />
        <RouteButton :to="REMINDER_TARGET[item.key]" size="sm" unavailable-text="对应页面还没有开放">去处理</RouteButton>
      </li>
      <li v-for="item in pending" :key="`pending-${item.kind}-${item.role_id ?? ''}`" class="pending-card__row">
        <StellaStatusLight status="warn" :label="item.label" :detail="detailOf(item)" />
        <!-- 角色文件的修改要重新加载这个角色才生效，重启服务不会重新读取（N2 契约 §5） -->
        <StellaButton v-if="canReload(item)" size="sm" @click="rolesStore.requestSwitch(item.role_id!)">重新加载角色</StellaButton>
      </li>
    </ul>

    <template v-if="globalPending.length" #footer>
      <span class="pending-card__hint">{{ globalPending.length === pending.length ? '以上修改' : '不属于某个角色的修改' }}重启服务后生效</span>
      <RestartServiceButton />
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaGlassCard, StellaStatusLight } from '@/components/ui'
import RestartServiceButton from '@/components/common/RestartServiceButton.vue'
import type { PendingRestartItem } from '@/api/system'
import type { ConsoleReminder, OnboardingStepKey } from '@/utils/console'
import { formatProjectDateTime } from '@/utils/time'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'
import RouteButton from './RouteButton.vue'

const props = defineProps<{ pending: PendingRestartItem[]; reminders: ConsoleReminder[] }>()

const rolesStore = useRolesStore()
const systemStore = useSystemStore()

const globalPending = computed(() => props.pending.filter(item => !item.role_id))

const isActiveRole = (item: PendingRestartItem) => Boolean(item.role_id) && item.role_id === systemStore.state?.active_role_id
const canReload = (item: PendingRestartItem) => isActiveRole(item)

function detailOf(item: PendingRestartItem) {
  const since = sinceText(item.since)
  if (!item.role_id) return since
  return [since, isActiveRole(item) ? '重新加载角色后生效' : '下次启用时生效'].filter(Boolean).join(' · ')
}

const REMINDER_TARGET: Record<OnboardingStepKey, string> = {
  backend: '/settings',
  provider: '/providers',
  role: '/roles',
  companion: '/roles'
}

function sinceText(value: string) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return `${formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })} 修改`
}
</script>

<style scoped>
.pending-card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  margin: 0;
  padding: 0;
  list-style: none;
}

.pending-card__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}

/* 小卡变窄后，说明换到下一行，标签不被挤断 */
.pending-card__row :deep(.stella-status-light) {
  flex: 1;
  flex-wrap: wrap;
  min-width: 0;
}

.pending-card__empty {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-tertiary);
}

.pending-card__hint {
  margin-right: auto;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
