<template>
  <div class="stella-select" :class="{ 'is-error': !!error }">
    <ElSelect
      :model-value="modelValue"
      :multiple="multiple"
      :filterable="filterable || allowCreate"
      :allow-create="allowCreate"
      :default-first-option="allowCreate"
      :clearable="clearable"
      :loading="loading"
      :disabled="disabled"
      :placeholder="placeholder"
      :aria-label="ariaLabel"
      :size="ELEMENT_SIZE[size]"
      popper-class="stella-select__popper"
      @update:model-value="emit('update:modelValue', $event)"
    >
      <ElOption
        v-for="option in options"
        :key="String(option.value)"
        :label="option.label"
        :value="option.value"
        :disabled="option.disabled"
      >
        <span class="stella-select__option">
          <span>{{ option.label }}</span>
          <ElIcon v-if="isSelected(option.value)" class="stella-select__check" aria-hidden="true"><Check /></ElIcon>
        </span>
      </ElOption>
      <template #empty>
        <StellaEmpty size="sm" :title="loading ? '加载中' : emptyText" />
      </template>
    </ElSelect>
    <p v-if="typeof error === 'string' && error" class="stella-select__error" role="alert">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { ElIcon, ElOption, ElSelect } from 'element-plus'
import { Check } from '@element-plus/icons-vue'
import StellaEmpty from './StellaEmpty.vue'
import { ELEMENT_SIZE, type StellaOption, type StellaOptionValue, type StellaSize } from './shared'

type SelectValue = StellaOptionValue | StellaOptionValue[] | null | undefined

const props = withDefaults(
  defineProps<{
    modelValue?: SelectValue
    options: StellaOption[]
    multiple?: boolean
    filterable?: boolean
    /** 允许输入列表里没有的值（例如手填模型名）；隐含 filterable */
    allowCreate?: boolean
    clearable?: boolean
    loading?: boolean
    disabled?: boolean
    placeholder?: string
    emptyText?: string
    error?: string | boolean
    size?: StellaSize
    ariaLabel?: string
  }>(),
  {
    modelValue: undefined,
    multiple: false,
    filterable: false,
    allowCreate: false,
    clearable: false,
    loading: false,
    disabled: false,
    placeholder: '请选择',
    emptyText: '暂无选项',
    error: undefined,
    size: 'md',
    ariaLabel: undefined
  }
)

const emit = defineEmits<{ 'update:modelValue': [value: SelectValue] }>()

function isSelected(value: StellaOptionValue) {
  return Array.isArray(props.modelValue) ? props.modelValue.includes(value) : props.modelValue === value
}
</script>

<style scoped>
.stella-select {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  width: 100%;
}

.stella-select :deep(.el-select__wrapper) {
  background-color: var(--color-bg-tertiary);
  box-shadow: 0 0 0 1px var(--color-border) inset;
}

.stella-select :deep(.el-select__wrapper:hover) {
  box-shadow: 0 0 0 1px var(--color-text-tertiary) inset;
}

.stella-select :deep(.el-select__wrapper.is-focused) {
  box-shadow: 0 0 0 1px var(--color-primary-purple) inset, var(--focus-halo);
}

.stella-select.is-error :deep(.el-select__wrapper),
.stella-select.is-error :deep(.el-select__wrapper.is-focused) {
  box-shadow: 0 0 0 1px var(--color-error) inset;
}

.stella-select :deep(.el-select__wrapper.is-disabled) {
  opacity: 0.4;
}

.stella-select__error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}

.stella-select__option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}
</style>

<style>
/* 弹层挂在 body 上，scoped 选择器够不到；只在本积木的 popper-class 下生效 */
.stella-select__popper .el-select-dropdown__item.is-hovering {
  background-color: var(--color-bg-hover);
}

.stella-select__popper .el-select-dropdown__item.is-selected {
  color: var(--color-primary-cyan);
  font-weight: var(--font-weight-medium);
}

.stella-select__popper .el-select-dropdown__item.is-selected::after {
  display: none;
}

.stella-select__popper .stella-select__check {
  color: var(--color-primary-cyan);
}
</style>
