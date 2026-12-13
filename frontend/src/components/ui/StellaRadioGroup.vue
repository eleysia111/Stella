<template>
  <div class="stella-radio-group" :class="{ 'is-error': !!error }">
    <ElRadioGroup
      :model-value="modelValue"
      :disabled="disabled"
      :aria-label="ariaLabel"
      @update:model-value="emit('update:modelValue', $event as StellaOptionValue)"
    >
      <ElRadio v-for="option in options" :key="String(option.value)" :value="option.value" :disabled="option.disabled">
        {{ option.label }}
      </ElRadio>
    </ElRadioGroup>
    <p v-if="typeof error === 'string' && error" class="stella-radio-group__error" role="alert">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { ElRadio, ElRadioGroup } from 'element-plus'
import type { StellaOption, StellaOptionValue } from './shared'

/** 2–5 个互斥选项且需要并排比较时优先用 StellaSegmented；选项多、说明长时用它。 */
withDefaults(
  defineProps<{
    modelValue?: StellaOptionValue
    options: StellaOption[]
    disabled?: boolean
    error?: string | boolean
    ariaLabel?: string
  }>(),
  { modelValue: undefined, disabled: false, error: undefined, ariaLabel: undefined }
)

const emit = defineEmits<{ 'update:modelValue': [value: StellaOptionValue] }>()
</script>

<style scoped>
.stella-radio-group {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.stella-radio-group :deep(.el-radio) {
  --el-radio-text-color: var(--color-text-secondary);
  --el-radio-input-bg-color: var(--color-bg-tertiary);
  --el-radio-input-border-color: var(--color-border);
  --el-radio-input-border-color-hover: var(--color-primary-cyan);
  --el-color-primary: var(--color-primary-purple);
}

.stella-radio-group :deep(.el-radio.is-checked .el-radio__label) {
  color: var(--color-text-primary);
}

.stella-radio-group.is-error :deep(.el-radio) {
  --el-radio-input-border-color: var(--color-error);
}

.stella-radio-group :deep(.el-radio.is-disabled) {
  opacity: 0.4;
}

.stella-radio-group :deep(.el-radio__original:focus-visible + .el-radio__inner) {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-radio-group__error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}
</style>
