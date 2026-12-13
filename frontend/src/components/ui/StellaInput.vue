<template>
  <div class="stella-input" :class="{ 'is-error': !!error }">
    <ElInput
      :model-value="modelValue"
      :type="type"
      :placeholder="placeholder"
      :clearable="clearable"
      :prefix-icon="prefixIcon"
      :maxlength="maxlength"
      :show-word-limit="showCount"
      :rows="rows"
      :autosize="autosize"
      :disabled="disabled"
      :readonly="readonly || loading"
      :aria-label="ariaLabel"
      :aria-invalid="error ? 'true' : undefined"
      :aria-describedby="errorText ? errorId : undefined"
      @update:model-value="emit('update:modelValue', $event)"
      @clear="emit('clear')"
      @keydown.enter="emit('enter', $event)"
    >
      <template v-if="loading && type !== 'textarea'" #suffix>
        <ElIcon class="animate-spin" aria-label="加载中"><Loading /></ElIcon>
      </template>
    </ElInput>
    <p v-if="errorText" :id="errorId" class="stella-input__error" role="alert">{{ errorText }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, useId } from 'vue'
import { ElIcon, ElInput } from 'element-plus'
import { Loading } from '@element-plus/icons-vue'
import type { StellaIcon } from './shared'

/**
 * 输入类积木的唯一实现：实色底、不加毛玻璃；focus 青色 1px 描边，无外发光。
 * error 传字符串时在下方显示文字；以后接入 StellaFormItem 时传 true 只变红框，文字由表单项显示。
 */
const props = withDefaults(
  defineProps<{
    modelValue?: string | number | null
    type?: 'text' | 'password' | 'textarea'
    placeholder?: string
    clearable?: boolean
    prefixIcon?: StellaIcon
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
    type: 'text',
    placeholder: '',
    clearable: false,
    prefixIcon: undefined,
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

const emit = defineEmits<{
  'update:modelValue': [value: string]
  clear: []
  enter: [event: KeyboardEvent | Event]
}>()

const errorId = `stella-input-error-${useId()}`
const errorText = computed(() => (typeof props.error === 'string' ? props.error : ''))
</script>

<style scoped>
.stella-input {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  width: 100%;
}

.stella-input :deep(.el-input),
.stella-input :deep(.el-textarea) {
  --el-input-bg-color: var(--color-bg-tertiary);
  --el-input-border-color: var(--color-border);
  --el-input-hover-border-color: var(--color-text-tertiary);
  --el-input-focus-border-color: var(--color-primary-cyan);
  --el-input-text-color: var(--color-text-primary);
  --el-input-placeholder-color: var(--color-text-tertiary);
  --el-input-border-radius: var(--radius-md);
}

.stella-input.is-error :deep(.el-input),
.stella-input.is-error :deep(.el-textarea) {
  --el-input-border-color: var(--color-error);
  --el-input-hover-border-color: var(--color-error);
  --el-input-focus-border-color: var(--color-error);
}

.stella-input :deep(.el-input.is-disabled),
.stella-input :deep(.el-textarea.is-disabled) {
  opacity: 0.4;
}

.stella-input :deep(.el-input__count),
.stella-input :deep(.el-textarea .el-input__count) {
  background: transparent;
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.stella-input__error {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-error);
}
</style>
