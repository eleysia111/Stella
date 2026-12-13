<template>
  <header class="header glass-card">
    <h1 class="header__title">{{ pageTitle }}</h1>

    <div class="header__right">
      <template v-if="!systemStore.setupRequired">
        <CompanionSwitcher />
        <SwitchCompanionDialog />
      </template>
      <RouterLink to="/diagnostics" class="header__health" :aria-label="`系统状态：${health.label}，查看诊断`">
        <StellaStatusLight :status="health.status" :label="health.label" />
      </RouterLink>
    </div>
  </header>
</template>

<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { StellaStatusLight } from '@/components/ui'
import { activeNavItem } from '@/config/navigation'
import { useSystemStore } from '@/stores/system'
import CompanionSwitcher from './CompanionSwitcher.vue'
import SwitchCompanionDialog from '@/components/roles/SwitchCompanionDialog.vue'

const route = useRoute()
const systemStore = useSystemStore()

const pageTitle = computed(() => activeNavItem(route.path)?.label ?? (route.meta.title as string | undefined) ?? 'Stella')

/**
 * 系统状态汇总灯：按 R4 契约取各项中最差的，规则见 utils/console.ts summarizeHealth。
 * D24：数据升级失败时服务本身还在，但渠道和角色数据都停着，灯直接显示错误
 */
const health = computed(() => (systemStore.dataUpgradeFailed
  ? { status: 'error' as const, label: '数据升级失败' }
  : systemStore.healthSummary))

onMounted(() => {
  if (!systemStore.lastUpdateTime && !systemStore.healthLoading) systemStore.checkHealth()
})
</script>

<style scoped>
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-lg);
  height: 64px;
  padding: 0 var(--spacing-xl);
  border-width: 0 0 1px 0;
  border-color: var(--color-border-light);
  border-radius: 0;
  box-shadow: none;
}

.header__title {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.header__right {
  display: flex;
  align-items: center;
  gap: var(--spacing-lg);
}

.header__health {
  padding: var(--spacing-xs) var(--spacing-sm);
  border-radius: var(--radius-md);
  color: inherit;
  text-decoration: none;
}

.header__health:hover {
  background: var(--color-bg-hover);
  text-decoration: none;
}

.header__health:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}
</style>
