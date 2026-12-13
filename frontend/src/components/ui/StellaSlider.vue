<template>
  <ElSlider
    class="stella-slider"
    :model-value="modelValue"
    :min="min"
    :max="max"
    :step="step"
    :disabled="disabled"
    :show-tooltip="showTooltip"
    :show-stops="showStops"
    :marks="marks"
    :format-tooltip="formatTooltip"
    :class="{ 'has-marks': marks }"
    :aria-label="ariaLabel"
    @update:model-value="emit('update:modelValue', $event as number)"
    @change="emit('change', $event as number)"
  />
</template>

<script setup lang="ts">
import { ElSlider } from 'element-plus'

/** 轨道 --color-border，已选段与滑块青色（线条角色）。替换 ConstellationGraph 的原生 range。 */
withDefaults(
  defineProps<{
    modelValue: number
    min?: number
    max?: number
    step?: number
    disabled?: boolean
    showTooltip?: boolean
    /** 分档滑块：显示刻度点 */
    showStops?: boolean
    /** 刻度下方的文字，键是取值 */
    marks?: Record<number, string>
    formatTooltip?: (value: number) => string | number
    ariaLabel: string
  }>(),
  { min: 0, max: 100, step: 1, disabled: false, showTooltip: true, showStops: false, marks: undefined, formatTooltip: undefined }
)

/** change 只在松手或键盘确认后触发一次，适合拖完才保存的场景 */
const emit = defineEmits<{ 'update:modelValue': [value: number]; change: [value: number] }>()
</script>

<style scoped>
.stella-slider {
  --el-slider-main-bg-color: var(--color-primary-cyan);
  --el-slider-runway-bg-color: var(--color-border);
  --el-slider-stop-bg-color: var(--color-bg-hover);
  --el-slider-disabled-color: var(--color-text-tertiary);
}

.stella-slider :deep(.el-slider__button) {
  background-color: var(--color-bg-tertiary);
  border: 2px solid var(--color-primary-cyan);
}

.stella-slider.has-marks {
  margin-bottom: var(--spacing-lg);
}

.stella-slider :deep(.el-slider__marks-text) {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  white-space: nowrap;
}

.stella-slider.is-disabled {
  opacity: 0.4;
}

.stella-slider :deep(.el-slider__button-wrapper:focus-visible) {
  outline: var(--focus-ring);
  outline-offset: 2px;
  border-radius: var(--radius-full);
}
</style>
