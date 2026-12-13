<template>
  <div class="stella-checkbox" :class="{ 'is-error': !!error }">
    <ElCheckboxGroup
      v-if="options"
      :model-value="(modelValue as (string | number)[]) ?? []"
      :disabled="disabled"
      :aria-label="ariaLabel"
      @update:model-value="emit('update:modelValue', $event as StellaOptionValue[])"
    >
      <ElCheckbox v-for="option in options" :key="String(option.value)" :value="option.value" :disabled="option.disabled">
        {{ option.label }}
      </ElCheckbox>
    </ElCheckboxGroup>
    <ElCheckbox
      v-else
      :model-value="Boolean(modelValue)"
      :disabled="disabled"
      :aria-label="ariaLabel"
      @update:model-value="emit('update:modelValue', Boolean($event))"
    >
      <slot>{{ label }}</slot>
    </ElCheckbox>
    <p v-if="typeof error === 'string' && error" class="stella-checkbox__error" role="alert">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { ElCheckbox, ElCheckboxGroup } from 'element-plus'
import type { StellaOption, StellaOptionValue } from './shared'

/** 传 options 时是一组多选（值为数组），不传时是单个勾选框（值为布尔）。选中为紫色实心块。
 * 单个勾选框不带文字时（如表情卡片角上的多选框）用 ariaLabel 给读屏一个名字。 */
withDefaults(
  defineProps<{
    modelValue?: boolean | StellaOptionValue[]
    options?: StellaOption[]
    label?: string
    disabled?: boolean
    error?: string | boolean
    ariaLabel?: string
  }>(),
  { modelValue: undefined, options: undefined, label: '', disabled: false, error: undefined, ariaLabel: undefined }
)

const emit = defineEmits<{ 'update:modelValue': [value: boolean | StellaOptionValue[]] }>()
</script>

<style scoped>
.stella-checkbox {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.stella-checkbox :deep(.el-checkbox) {
  --el-checkbox-text-color: var(--color-text-secondary);
  --el-checkbox-checked-text-color: var(--color-text-primary);
  --el-checkbox-bg-color: var(--color-bg-tertiary);
  --el-checkbox-input-border: 1px solid var(--color-border);
  --el-checkbox-input-border-color-hover: var(--color-primary-cyan);
  --el-checkbox-checked-bg-color: var(--color-primary-purple);
  --el-checkbox-checked-input-border-color: var(--color-primary-purple);
  --el-checkbox-checked-icon-color: var(--color-text-primary);
}

.stella-checkbox.is-error :deep(.el-checkbox) {
  --el-checkbox-input-border: 1px solid var(--color-error);
}

.stella-checkbox :deep(.el-checkbox.is-disabled) {
  opacity: 0.4;
}

.stella-checkbox :deep(.el-checkbox__original:focus-visible + .el-checkbox__inner) {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-checkbox__error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}
</style>
