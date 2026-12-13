<template>
  <ElSegmented
    class="stella-segmented"
    :model-value="modelValue"
    :options="options"
    :disabled="disabled"
    :aria-label="ariaLabel"
    :size="ELEMENT_SIZE[size]"
    @update:model-value="emit('update:modelValue', $event as StellaOptionValue)"
  />
</template>

<script setup lang="ts">
import { ElSegmented } from 'element-plus'
import { ELEMENT_SIZE, type StellaOption, type StellaOptionValue, type StellaSize } from './shared'

/** 2–5 个互斥选项（时间粒度、视图切换）；胶囊外框，选中块紫色实心。 */
withDefaults(
  defineProps<{
    modelValue?: StellaOptionValue
    options: StellaOption[]
    disabled?: boolean
    size?: StellaSize
    ariaLabel: string
  }>(),
  { modelValue: undefined, disabled: false, size: 'md' }
)

const emit = defineEmits<{ 'update:modelValue': [value: StellaOptionValue] }>()
</script>

<style scoped>
/*
 * B2 契约 §3.2：冷银微凹外槽 + 天蓝釉面滑块（同主按钮渐变）+ 白字。
 * 修掉主题 B 里「紫底配黑字」对比度不够的问题。滑块圆角 9px，比按钮小一档。
 */
.stella-segmented {
  --el-segmented-bg-color: rgba(226, 238, 250, 0.72);
  --el-segmented-color: var(--color-text-secondary);
  --el-segmented-item-hover-color: var(--color-text-primary);
  --el-segmented-item-hover-bg-color: var(--color-bg-hover);
  --el-segmented-item-active-bg-color: var(--color-bg-hover);
  --el-segmented-item-selected-color: var(--color-on-primary);
  --el-segmented-item-selected-bg-color: var(--brand-end);
  --el-segmented-item-disabled-color: var(--color-text-tertiary);
  --el-border-radius-base: var(--radius-segment);
  border: 1px solid var(--card-line);
  border-radius: var(--radius-button);
  box-shadow: inset 0 1px 2px rgba(15, 23, 42, 0.06);
}

.stella-segmented :deep(.el-segmented__item),
.stella-segmented :deep(.el-segmented__item-selected) {
  border-radius: var(--radius-segment);
}

.stella-segmented :deep(.el-segmented__item-selected) {
  background-image: var(--gradient-brand);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.52);
}

.stella-segmented.is-disabled {
  opacity: 0.4;
}

.stella-segmented :deep(.el-segmented__item-input:focus-visible + .el-segmented__item-label) {
  outline: var(--focus-ring);
  outline-offset: 2px;
}
</style>
