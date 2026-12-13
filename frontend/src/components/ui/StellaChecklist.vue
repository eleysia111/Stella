<template>
  <ul class="stella-checklist" :aria-label="ariaLabel">
    <li v-for="item in items" :key="item.key" class="stella-checklist__item" :class="`is-${item.status}`">
      <ElIcon class="stella-checklist__icon" aria-hidden="true">
        <component :is="ICONS[item.status]" />
      </ElIcon>
      <div class="stella-checklist__content">
        <p class="stella-checklist__title">
          {{ item.title }}
          <span class="stella-checklist__status">{{ STATUS_TEXT[item.status] }}</span>
        </p>
        <p v-if="item.status === 'blocked' && item.blockedReason" class="stella-checklist__description">
          {{ item.blockedReason }}
        </p>
        <p v-else-if="item.description" class="stella-checklist__description">{{ item.description }}</p>
      </div>
      <div v-if="$slots[`action-${item.key}`]" class="stella-checklist__action">
        <slot :name="`action-${item.key}`" :item="item" />
      </div>
    </li>
  </ul>
</template>

<script setup lang="ts">
import { ElIcon } from 'element-plus'
import { CircleCheck, Lock, Remove, Aim } from '@element-plus/icons-vue'

export interface StellaChecklistItem {
  key: string
  title: string
  description?: string
  status: 'done' | 'current' | 'todo' | 'blocked'
  blockedReason?: string
}

/**
 * 控制台入门清单。状态同时用图标和文字表达（不只靠颜色）；
 * 每项操作按钮放在 `action-<key>` 插槽里。
 */
withDefaults(defineProps<{ items: StellaChecklistItem[]; ariaLabel?: string }>(), { ariaLabel: '入门清单' })

const ICONS = { done: CircleCheck, current: Aim, todo: Remove, blocked: Lock }
const STATUS_TEXT = { done: '已完成', current: '进行中', todo: '未开始', blocked: '未解锁' }
</script>

<style scoped>
.stella-checklist {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
}

.stella-checklist__item {
  --item-color: var(--color-text-tertiary);
  display: flex;
  align-items: flex-start;
  gap: var(--spacing-md);
  padding: var(--spacing-md) 0;
  border-bottom: 1px solid var(--color-border-light);
}

.stella-checklist__item:last-child {
  border-bottom: none;
}

.stella-checklist__item.is-done { --item-color: var(--color-success); }
.stella-checklist__item.is-current { --item-color: var(--color-primary-cyan); }

.stella-checklist__icon {
  margin-top: var(--spacing-xs);
  color: var(--item-color);
  flex-shrink: 0;
}

.stella-checklist__content {
  flex: 1;
  min-width: 0;
}

.stella-checklist__title {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-primary);
}

.stella-checklist__item.is-done .stella-checklist__title,
.stella-checklist__item.is-blocked .stella-checklist__title {
  color: var(--color-text-secondary);
}

.stella-checklist__status {
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-regular);
  color: var(--item-color);
}

.stella-checklist__description {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.stella-checklist__action {
  flex-shrink: 0;
}
</style>
