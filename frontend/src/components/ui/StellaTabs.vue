<template>
  <ElTabs
    class="stella-tabs"
    :model-value="modelValue"
    @update:model-value="emit('update:modelValue', String($event))"
  >
    <ElTabPane v-for="tab in tabs" :key="tab.name" :name="tab.name" :disabled="tab.disabled" :lazy="lazy">
      <template #label>
        <span class="stella-tabs__label">
          {{ tab.label }}
          <span v-if="tab.badge !== undefined" class="stella-tabs__badge">{{ tab.badge }}</span>
        </span>
      </template>
      <slot :name="tab.name" />
    </ElTabPane>
  </ElTabs>
</template>

<script setup lang="ts">
import { ElTabPane, ElTabs } from 'element-plus'

export interface StellaTab {
  label: string
  name: string
  disabled?: boolean
  badge?: string | number
}

/** 只用 line 型：当前项青字 + 青色 2px 下划线。各页内容放在与 tab.name 同名的插槽里。 */
withDefaults(defineProps<{ modelValue: string; tabs: StellaTab[]; lazy?: boolean }>(), { lazy: false })

const emit = defineEmits<{ 'update:modelValue': [value: string] }>()
</script>

<style scoped>
.stella-tabs :deep(.el-tabs__item) {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-body);
  transition: color var(--transition-fast) var(--easing-ease-out);
}

.stella-tabs :deep(.el-tabs__item:hover) {
  color: var(--color-text-primary);
}

.stella-tabs :deep(.el-tabs__item.is-active) {
  color: var(--color-primary-cyan);
}

.stella-tabs :deep(.el-tabs__item.is-disabled) {
  opacity: 0.4;
  cursor: not-allowed;
}

.stella-tabs :deep(.el-tabs__item:focus-visible) {
  outline: var(--focus-ring);
  outline-offset: -1px;
  box-shadow: none;
}

.stella-tabs :deep(.el-tabs__active-bar) {
  background-color: var(--color-primary-cyan);
}

.stella-tabs :deep(.el-tabs__nav-wrap::after) {
  height: 1px;
  background-color: var(--color-border-light);
}

.stella-tabs__label {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-xs);
}

.stella-tabs__badge {
  padding: 0 var(--spacing-xs);
  border: 1px solid currentColor;
  border-radius: var(--radius-full);
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
}
</style>
