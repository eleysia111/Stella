<template>
  <StellaInput
    type="textarea"
    :model-value="modelValue"
    :placeholder="placeholder"
    :maxlength="maxlength"
    :show-count="showCount && maxlength !== undefined"
    :rows="rows"
    :autosize="autosize"
    :disabled="disabled"
    :readonly="readonly || loading"
    :error="error"
    :aria-label="ariaLabel"
    @update:model-value="emit('update:modelValue', $event)"
  />
</template>

<script setup lang="ts">
import StellaInput from './StellaInput.vue'

/** showCount 依赖 maxlength；没有上限时不显示计数。 */
withDefaults(
  defineProps<{
    modelValue?: string | null
    placeholder?: string
    maxlength?: number
    showCount?: boolean
    rows?: number
    autosize?: boolean | { minRows?: number; maxRows?: number }
    disabled?: boolean
    readonly?: boolean
    loading?: boolean
    error?: string | boolean
    ariaLabel?: string
  }>(),
  {
    modelValue: '',
    placeholder: '',
    maxlength: undefined,
    showCount: false,
    rows: 3,
    autosize: false,
    disabled: false,
    readonly: false,
    loading: false,
    error: undefined,
    ariaLabel: undefined
  }
)

const emit = defineEmits<{ 'update:modelValue': [value: string] }>()
</script>
