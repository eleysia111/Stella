<template>
  <ElTooltip :content="content" :placement="placement" :disabled="disabled" :show-after="300" effect="dark">
    <slot />
  </ElTooltip>
</template>

<script setup lang="ts">
import { ElTooltip } from 'element-plus'

/** 实色底（element-overrides 里 --el-popper-bg-color-dark），不加毛玻璃；300ms 后显示。 */
withDefaults(
  defineProps<{
    content: string
    placement?: 'top' | 'bottom' | 'left' | 'right'
    disabled?: boolean
  }>(),
  { placement: 'top', disabled: false }
)
</script>
