<template>
  <aside class="sidebar glass-card">
    <RouterLink to="/" class="sidebar__brand" aria-label="Stella 控制台">
      <img src="@/assets/images/logos/logo_icon_only.png" alt="" class="sidebar__logo" />
      <span class="sidebar__title">Stella</span>
    </RouterLink>

    <nav class="sidebar__nav" aria-label="主导航">
      <RouterLink
        v-if="!setupRequired"
        :to="HOME_NAV.path"
        class="sidebar__item"
        :class="{ 'is-active': current?.path === HOME_NAV.path }"
        :aria-current="current?.path === HOME_NAV.path ? 'page' : undefined"
      >
        <ElIcon class="sidebar__icon" aria-hidden="true"><component :is="HOME_NAV.icon" /></ElIcon>
        <span>{{ HOME_NAV.label }}</span>
      </RouterLink>
      <StellaTooltip v-else content="先导入或新建一个角色" placement="right">
        <span class="sidebar__item is-disabled" aria-disabled="true" tabindex="0">
          <ElIcon class="sidebar__icon" aria-hidden="true"><component :is="HOME_NAV.icon" /></ElIcon>
          <span>{{ HOME_NAV.label }}</span>
        </span>
      </StellaTooltip>

      <section v-for="group in groups" :key="group.key" class="sidebar__group" :aria-labelledby="`nav-${group.key}`">
        <h2 :id="`nav-${group.key}`" class="sidebar__group-title">{{ group.label }}</h2>
        <template v-for="item in group.items" :key="item.path">
          <RouterLink
            v-if="!setupRequired || ['/providers', '/settings', '/diagnostics'].includes(item.path)"
            :to="item.path"
            class="sidebar__item"
            :class="{ 'is-active': current?.path === item.path }"
            :aria-current="current?.path === item.path ? 'page' : undefined"
          >
            <ElIcon class="sidebar__icon" aria-hidden="true"><component :is="item.icon" /></ElIcon>
            <span>{{ item.label }}</span>
          </RouterLink>
          <StellaTooltip v-else content="先导入或新建一个角色" placement="right">
            <span class="sidebar__item is-disabled" aria-disabled="true" tabindex="0">
              <ElIcon class="sidebar__icon" aria-hidden="true"><component :is="item.icon" /></ElIcon>
              <span>{{ item.label }}</span>
            </span>
          </StellaTooltip>
        </template>
      </section>
    </nav>
  </aside>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { ElIcon } from 'element-plus'
import { HOME_NAV, NAV_GROUPS, activeNavItem } from '@/config/navigation'
import { StellaTooltip } from '@/components/ui'
import { useSystemStore } from '@/stores/system'

/**
 * 侧栏按规划 §4 分「伴侣 / 角色 / 系统」三组，控制台放首位（审计 F10）。
 * 伴侣切换移到顶栏「当前伴侣」，侧栏不再放伴侣卡片和切换抽屉。
 */
const route = useRoute()
const systemStore = useSystemStore()
const setupRequired = computed(() => systemStore.setupRequired)
const groups = NAV_GROUPS.filter(group => group.items.length > 0)
const current = computed(() => activeNavItem(route.path))
</script>

<style scoped>
.sidebar {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xl);
  width: 240px;
  padding: var(--spacing-lg);
  border-width: 0 1px 0 0;
  border-color: var(--color-border-light);
  border-radius: 0;
  /* 侧栏是冷灰蓝实底，不透天空（DESIGN.md §5.4，B2 去掉暖米灰） */
  background: var(--color-bg-secondary);
  box-shadow: none;
}

.sidebar__brand {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-xs);
  border-radius: var(--radius-md);
  color: var(--color-text-primary);
  text-decoration: none;
}

.sidebar__brand:hover {
  text-decoration: none;
  color: var(--color-text-primary);
}

.sidebar__brand:focus-visible,
.sidebar__item:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.sidebar__logo {
  width: 32px;
  height: 32px;
  border-radius: var(--radius-md);
}

.sidebar__title {
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
}

.sidebar__nav {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.sidebar__group {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.sidebar__group-title {
  margin: 0;
  padding: 0 var(--spacing-md);
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-medium);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.sidebar__item {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
  border-radius: var(--radius-md);
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  text-decoration: none;
  transition:
    background-color var(--transition-fast) var(--easing-ease-out),
    color var(--transition-fast) var(--easing-ease-out);
}

.sidebar__item:hover {
  background-color: var(--color-bg-hover);
  color: var(--color-text-primary);
  text-decoration: none;
}

/* 当前项：淡蓝底 + 深蓝字 + 左侧 3px 品牌天蓝竖条 + 顶边 1px 高光（B2 §3.6；竖条与主按钮共用品牌渐变 token） */
.sidebar__item.is-active {
  background-color: var(--color-primary-tint);
  box-shadow: var(--highlight-top);
  color: var(--color-primary-pressed);
  font-weight: var(--font-weight-semibold);
}

.sidebar__item.is-disabled {
  color: var(--color-text-tertiary);
  cursor: not-allowed;
}

.sidebar__item.is-disabled:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.sidebar__item.is-active::before {
  content: '';
  position: absolute;
  top: var(--spacing-sm);
  bottom: var(--spacing-sm);
  left: 0;
  width: 3px;
  border-radius: var(--radius-sm);
  background: var(--gradient-brand-vertical);
}

.sidebar__icon {
  font-size: var(--font-size-subhead);
}
</style>
