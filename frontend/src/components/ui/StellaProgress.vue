<template>
  <div class="stella-progress" :class="`is-${status}`">
    <div
      class="stella-progress__track"
      role="progressbar"
      :aria-label="label"
      aria-valuemin="0"
      :aria-valuemax="safeMax"
      :aria-valuenow="safeValue"
      :aria-valuetext="text || undefined"
    >
      <div class="stella-progress__fill" :style="{ width: `${percent}%` }" />
    </div>
    <span v-if="text" class="stella-progress__text">{{ text }}</span>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'

/**
 * 确定进度条（v1.2 G35）：value / max，主色实心填充；error 态换成错误色，done 态换成成功色。
 * 没有循环动效（不做不确定进度的来回滑动），宽度变化 200ms ease-out，reduced-motion 由 main.css 全局关闭。
 */
const props = withDefaults(
  defineProps<{ value: number; max: number; label: string; text?: string; status?: 'normal' | 'done' | 'error' }>(),
  { text: '', status: 'normal' }
)

const safeMax = computed(() => (Number.isFinite(props.max) && props.max > 0 ? props.max : 0))
const safeValue = computed(() => Math.min(Math.max(Number.isFinite(props.value) ? props.value : 0, 0), safeMax.value))
const percent = computed(() => (safeMax.value ? Math.round((safeValue.value / safeMax.value) * 100) : 0))
</script>

<style scoped>
.stella-progress {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.stella-progress__track {
  height: var(--spacing-sm);
  overflow: hidden;
  border-radius: var(--radius-full);
  background: var(--color-bg-hover);
  box-shadow: inset 0 1px 2px rgba(15, 23, 42, 0.06);
}

.stella-progress__fill {
  height: 100%;
  border-radius: var(--radius-full);
  background: var(--color-primary-purple);
  transition: width var(--transition-normal) var(--easing-ease-out);
}

.stella-progress.is-done .stella-progress__fill {
  background: var(--color-success);
}

.stella-progress.is-error .stella-progress__fill {
  background: var(--color-error);
}

.stella-progress__text {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
  font-variant-numeric: tabular-nums;
}
</style>
