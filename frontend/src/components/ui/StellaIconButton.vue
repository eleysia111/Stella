<template>
  <ElTooltip :content="label" placement="top" :show-after="300" effect="dark">
    <ElButton
      class="stella-icon-button"
      :class="`stella-icon-button--${variant}`"
      :size="ELEMENT_SIZE[size]"
      :icon="icon"
      :aria-label="label"
      :loading="loading"
      :disabled="disabled"
      circle
      @click="emit('click', $event)"
    />
  </ElTooltip>
</template>

<script setup lang="ts">
import { ElButton, ElTooltip } from 'element-plus'
import { ELEMENT_SIZE, type StellaIcon, type StellaSize } from './shared'

/** 只有图标没有文字的按钮必须用它：label 同时作 aria-label 与 Tooltip。 */
withDefaults(
  defineProps<{
    icon: StellaIcon
    label: string
    variant?: 'ghost' | 'secondary'
    size?: StellaSize
    loading?: boolean
    disabled?: boolean
  }>(),
  { variant: 'ghost', size: 'md', loading: false, disabled: false }
)

const emit = defineEmits<{ click: [event: MouseEvent] }>()
</script>

<style scoped>
.stella-icon-button {
  --el-button-disabled-bg-color: var(--el-button-bg-color);
  --el-button-disabled-border-color: var(--el-button-border-color);
  --el-button-disabled-text-color: var(--el-button-text-color);
  transition:
    background-color var(--transition-fast) var(--easing-ease-out),
    color var(--transition-fast) var(--easing-ease-out);
}

.stella-icon-button:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-icon-button.is-disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.stella-icon-button--ghost {
  --el-button-bg-color: transparent;
  --el-button-border-color: transparent;
  --el-button-text-color: var(--color-text-secondary);
  --el-button-hover-bg-color: var(--color-bg-hover);
  --el-button-hover-border-color: transparent;
  --el-button-hover-text-color: var(--color-text-primary);
  --el-button-active-bg-color: var(--color-bg-hover);
  --el-button-active-border-color: transparent;
  --el-button-active-text-color: var(--color-text-primary);
}

.stella-icon-button--secondary {
  --el-button-bg-color: var(--color-bg-tertiary);
  --el-button-border-color: var(--color-border);
  --el-button-text-color: var(--color-text-primary);
  --el-button-hover-bg-color: var(--color-bg-hover);
  --el-button-hover-border-color: var(--color-border);
  --el-button-hover-text-color: var(--color-text-primary);
  --el-button-active-bg-color: var(--color-bg-hover);
  --el-button-active-border-color: var(--color-text-tertiary);
  --el-button-active-text-color: var(--color-text-primary);
}
</style>
