<template>
  <div class="stella-date-picker" :class="{ 'is-error': !!error }">
    <ElDatePicker
      :model-value="modelValue"
      :type="type"
      :value-format="valueFormat"
      :placeholder="placeholder"
      :start-placeholder="startPlaceholder"
      :end-placeholder="endPlaceholder"
      :disabled="disabled || loading"
      :clearable="clearable"
      :disabled-date="disabledDate"
      :aria-label="ariaLabel"
      range-separator="至"
      popper-class="stella-date-picker__popper"
      @update:model-value="emit('update:modelValue', $event)"
    />
    <p v-if="typeof error === 'string' && error" class="stella-date-picker__error" role="alert">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { ElDatePicker } from 'element-plus'

/**
 * valueFormat 默认输出 ISO 日期字符串（date / daterange 为 YYYY-MM-DD），
 * 不把 Date 对象交给业务层，避免再按本机时区解释。
 * 「今天」由 Element 按本机日历判定；需要按项目时区禁用日期时，经 disabledDate 传入。
 */
type DateValue = string | [string, string] | null | undefined

const props = withDefaults(
  defineProps<{
    modelValue?: DateValue
    type?: 'date' | 'daterange' | 'datetime'
    valueFormat?: string
    placeholder?: string
    startPlaceholder?: string
    endPlaceholder?: string
    disabled?: boolean
    loading?: boolean
    clearable?: boolean
    error?: string | boolean
    disabledDate?: (date: Date) => boolean
    ariaLabel?: string
  }>(),
  {
    modelValue: undefined,
    type: 'date',
    valueFormat: undefined,
    placeholder: '选择日期',
    startPlaceholder: '开始日期',
    endPlaceholder: '结束日期',
    disabled: false,
    loading: false,
    clearable: true,
    error: undefined,
    disabledDate: undefined,
    ariaLabel: undefined
  }
)

const emit = defineEmits<{ 'update:modelValue': [value: DateValue] }>()

const valueFormat = props.valueFormat ?? (props.type === 'datetime' ? 'YYYY-MM-DDTHH:mm:ss' : 'YYYY-MM-DD')
</script>

<style scoped>
.stella-date-picker {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  width: 100%;
}

.stella-date-picker :deep(.el-input),
.stella-date-picker :deep(.el-range-editor) {
  --el-input-bg-color: var(--color-bg-tertiary);
  --el-input-border-color: var(--color-border);
  --el-input-hover-border-color: var(--color-text-tertiary);
  --el-input-focus-border-color: var(--color-primary-cyan);
  width: 100%;
}

.stella-date-picker.is-error :deep(.el-input),
.stella-date-picker.is-error :deep(.el-range-editor) {
  --el-input-border-color: var(--color-error);
  --el-input-hover-border-color: var(--color-error);
  --el-input-focus-border-color: var(--color-error);
}

.stella-date-picker :deep(.is-disabled) {
  opacity: 0.4;
}

.stella-date-picker__error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}
</style>

<style>
/*
 * 面板挂在 body 上。普通日期 secondary；今天静态青色 1px 圆环；选中紫色实心圆；区间内 hover 底色。
 * Element 在 .el-date-picker / .el-date-range-picker 上重新声明了 --el-datepicker-*，
 * 只挂在 popper 上会被内层覆盖，所以面板本身也要声明一次。
 */
.stella-date-picker__popper,
.stella-date-picker__popper .el-date-picker,
.stella-date-picker__popper .el-date-range-picker {
  --el-datepicker-text-color: var(--color-text-secondary);
  --el-datepicker-hover-text-color: var(--color-primary-cyan);
  --el-datepicker-active-color: var(--color-primary-purple);
  --el-datepicker-inrange-bg-color: var(--color-bg-hover);
  --el-datepicker-inrange-hover-bg-color: var(--color-bg-hover);
  --el-datepicker-header-text-color: var(--color-text-secondary);
  --el-datepicker-icon-color: var(--color-text-secondary);
  --el-datepicker-inner-border-color: var(--glass-border);
  --el-datepicker-off-text-color: var(--color-text-tertiary);
}

.stella-date-picker__popper .el-picker-panel {
  background: transparent;
  color: var(--color-text-secondary);
}

.stella-date-picker__popper .el-date-table td.today .el-date-table-cell__text {
  color: var(--color-primary-cyan);
  box-shadow: 0 0 0 1px var(--color-primary-cyan) inset;
  font-weight: var(--font-weight-medium);
}

.stella-date-picker__popper .el-date-table td.current:not(.disabled) .el-date-table-cell__text,
.stella-date-picker__popper .el-date-table td.start-date .el-date-table-cell__text,
.stella-date-picker__popper .el-date-table td.end-date .el-date-table-cell__text {
  color: var(--color-text-primary);
  background-color: var(--color-primary-purple);
  box-shadow: none;
}
</style>
