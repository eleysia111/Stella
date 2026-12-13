<template>
  <ElPopover :title="title" :width="width" :trigger="trigger" :placement="placement" popper-class="stella-popover">
    <template #reference>
      <slot name="reference" />
    </template>
    <slot />
  </ElPopover>
</template>

<script setup lang="ts">
import { ElPopover } from 'element-plus'

/** 弹层毛玻璃来自 element-overrides 的 .el-popper.is-light。 */
withDefaults(
  defineProps<{
    title?: string
    width?: number | string
    trigger?: 'click' | 'hover' | 'focus'
    placement?: 'top' | 'bottom' | 'left' | 'right'
  }>(),
  { title: '', width: 280, trigger: 'click', placement: 'bottom' }
)
</script>

<style>
.stella-popover.el-popover {
  --el-popover-title-text-color: var(--color-text-primary);
  color: var(--color-text-secondary);
  border-radius: var(--radius-md);
  padding: var(--spacing-md);
  font-size: var(--font-size-body);
}
</style>
