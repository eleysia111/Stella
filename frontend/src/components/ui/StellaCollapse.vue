<template>
  <ElCollapse
    class="stella-collapse"
    :model-value="modelValue"
    :accordion="accordion"
    @update:model-value="emit('update:modelValue', normalize($event))"
  >
    <ElCollapseItem v-for="item in items" :key="item.name" :name="item.name" :disabled="item.disabled">
      <template #title>
        <span class="stella-collapse__title">
          <span class="stella-collapse__label">{{ item.title }}</span>
          <span v-if="item.description" class="stella-collapse__description">{{ item.description }}</span>
        </span>
      </template>
      <slot :name="item.name" />
    </ElCollapseItem>
  </ElCollapse>
</template>

<script setup lang="ts">
import { ElCollapse, ElCollapseItem } from 'element-plus'

export interface StellaCollapseItem {
  name: string
  title: string
  description?: string
  disabled?: boolean
}

/**
 * 专家模式、高级设置这类默认折叠的区块。modelValue 是展开项的 name 列表（accordion 时最多一项）；
 * 默认传空数组即为全部折叠。各项内容放在与 item.name 同名的插槽里。
 */
withDefaults(defineProps<{ modelValue: string[]; items: StellaCollapseItem[]; accordion?: boolean }>(), {
  accordion: false
})

const emit = defineEmits<{ 'update:modelValue': [value: string[]] }>()

function normalize(value: unknown): string[] {
  if (Array.isArray(value)) return value.map(String)
  return value === '' || value === undefined || value === null ? [] : [String(value)]
}
</script>

<style scoped>
.stella-collapse {
  --el-collapse-header-bg-color: transparent;
  --el-collapse-content-bg-color: transparent;
  --el-collapse-header-text-color: var(--color-text-primary);
  --el-collapse-content-text-color: var(--color-text-secondary);
  --el-collapse-border-color: var(--color-border-light);
  --el-collapse-header-font-size: var(--font-size-body);
  --el-collapse-content-font-size: var(--font-size-body);
  border-top: 1px solid var(--color-border-light);
  border-bottom: 1px solid var(--color-border-light);
}

.stella-collapse :deep(.el-collapse-item__header) {
  height: auto;
  min-height: 48px;
  padding: var(--spacing-sm) 0;
  line-height: var(--line-height-normal);
  transition: color var(--transition-fast) var(--easing-ease-out);
}

.stella-collapse :deep(.el-collapse-item__header:hover) {
  color: var(--color-primary-cyan);
}

.stella-collapse :deep(.el-collapse-item__header.focusing:focus:not(:hover)),
.stella-collapse :deep(.el-collapse-item__header:focus-visible) {
  color: var(--color-primary-cyan);
  outline: var(--focus-ring);
  outline-offset: -1px;
}

.stella-collapse :deep(.el-collapse-item.is-disabled .el-collapse-item__header) {
  opacity: 0.4;
  cursor: not-allowed;
}

.stella-collapse :deep(.el-collapse-item__content) {
  padding-bottom: var(--spacing-lg);
}

.stella-collapse__title {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.stella-collapse__label {
  font-weight: var(--font-weight-medium);
}

.stella-collapse__description {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
