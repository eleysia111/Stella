<template>
  <label class="stella-switch" :class="{ 'is-disabled': disabled }">
    <ElSwitch
      :model-value="modelValue"
      :loading="loading"
      :disabled="disabled"
      :aria-label="label"
      @update:model-value="emit('update:modelValue', Boolean($event))"
    />
    <span class="stella-switch__label">{{ label }}</span>
  </label>
</template>

<script setup lang="ts">
import { ElSwitch } from 'element-plus'

/** 开为紫色实心，关为 --color-border；label 必填，写在开关右侧。 */
withDefaults(
  defineProps<{ modelValue: boolean; label: string; loading?: boolean; disabled?: boolean }>(),
  { loading: false, disabled: false }
)

const emit = defineEmits<{ 'update:modelValue': [value: boolean] }>()
</script>

<style scoped>
.stella-switch {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-sm);
  cursor: pointer;
}

.stella-switch.is-disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.stella-switch :deep(.el-switch) {
  --el-switch-on-color: var(--color-primary-purple);
  --el-switch-off-color: var(--color-border);
  --el-switch-border-color: transparent;
}

.stella-switch :deep(.el-switch.is-disabled) {
  opacity: 1;
}

.stella-switch :deep(.el-switch__input:focus-visible ~ .el-switch__core) {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-switch__label {
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}
</style>
