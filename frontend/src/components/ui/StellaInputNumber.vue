<template>
  <div class="stella-input-number" :class="{ 'is-error': !!error }">
    <ElInputNumber
      :model-value="modelValue ?? undefined"
      :min="min"
      :max="max"
      :step="step"
      :precision="precision"
      :disabled="disabled || loading"
      :placeholder="placeholder"
      :aria-label="ariaLabel"
      controls-position="right"
      @update:model-value="emit('update:modelValue', $event ?? null)"
    />
    <p v-if="typeof error === 'string' && error" class="stella-input-number__error" role="alert">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { ElInputNumber } from 'element-plus'

withDefaults(
  defineProps<{
    modelValue?: number | null
    min?: number
    max?: number
    step?: number
    precision?: number
    disabled?: boolean
    loading?: boolean
    placeholder?: string
    error?: string | boolean
    ariaLabel?: string
  }>(),
  {
    modelValue: null,
    min: Number.NEGATIVE_INFINITY,
    max: Number.POSITIVE_INFINITY,
    step: 1,
    precision: undefined,
    disabled: false,
    loading: false,
    placeholder: '',
    error: undefined,
    ariaLabel: undefined
  }
)

const emit = defineEmits<{ 'update:modelValue': [value: number | null] }>()
</script>

<style scoped>
.stella-input-number {
  display: inline-flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.stella-input-number :deep(.el-input) {
  --el-input-bg-color: var(--color-bg-tertiary);
  --el-input-border-color: var(--color-border);
  --el-input-hover-border-color: var(--color-text-tertiary);
  --el-input-focus-border-color: var(--color-primary-cyan);
}

.stella-input-number.is-error :deep(.el-input) {
  --el-input-border-color: var(--color-error);
  --el-input-hover-border-color: var(--color-error);
  --el-input-focus-border-color: var(--color-error);
}

.stella-input-number :deep(.el-input-number__increase),
.stella-input-number :deep(.el-input-number__decrease) {
  background: var(--color-bg-hover);
  color: var(--color-text-secondary);
}

.stella-input-number :deep(.el-input-number.is-disabled) {
  opacity: 0.4;
}

.stella-input-number__error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}
</style>
