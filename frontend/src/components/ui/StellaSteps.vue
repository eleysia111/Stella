<template>
  <ol class="stella-steps" :aria-label="ariaLabel">
    <li
      v-for="(step, index) in steps"
      :key="step.title"
      class="stella-steps__item"
      :class="`is-${stateOf(index)}`"
      :aria-current="index === active ? 'step' : undefined"
    >
      <component
        :is="index < active ? 'button' : 'span'"
        :type="index < active ? 'button' : undefined"
        class="stella-steps__trigger"
        :aria-label="index < active ? `回到第 ${index + 1} 步：${step.title}` : undefined"
        @click="index < active && emit('change', index)"
      >
        <span class="stella-steps__marker" aria-hidden="true">
          <ElIcon v-if="stateOf(index) === 'finish'"><Check /></ElIcon>
          <ElIcon v-else-if="stateOf(index) === 'error'"><Close /></ElIcon>
          <template v-else>{{ index + 1 }}</template>
        </span>
        <span class="stella-steps__text">
          <span class="stella-steps__title">{{ step.title }}</span>
          <span v-if="step.description" class="stella-steps__description">{{ step.description }}</span>
        </span>
      </component>
      <span v-if="index < steps.length - 1" class="stella-steps__line" aria-hidden="true" />
    </li>
  </ol>
</template>

<script setup lang="ts">
import { ElIcon } from 'element-plus'
import { Check, Close } from '@element-plus/icons-vue'

export interface StellaStep {
  title: string
  description?: string
  status?: 'error'
}

/**
 * 自研而非 ElSteps：裁决要求「已完成步可点回退、未开始步不可跳」，
 * ElSteps 没有点击语义，包一层还要另做键盘可达。已完成步渲染为 button，其余为 span。
 */
const props = withDefaults(defineProps<{ active: number; steps: StellaStep[]; ariaLabel?: string }>(), {
  ariaLabel: '步骤'
})

const emit = defineEmits<{ change: [index: number] }>()

function stateOf(index: number): 'finish' | 'process' | 'wait' | 'error' {
  if (props.steps[index]?.status === 'error') return 'error'
  if (index < props.active) return 'finish'
  if (index === props.active) return 'process'
  return 'wait'
}
</script>

<style scoped>
.stella-steps {
  display: flex;
  gap: var(--spacing-sm);
  margin: 0;
  padding: 0;
  list-style: none;
}

.stella-steps__item {
  --step-color: var(--color-border);
  display: flex;
  flex: 1;
  align-items: center;
  gap: var(--spacing-sm);
  min-width: 0;
}

.stella-steps__item:last-child {
  flex: 0 0 auto;
}

.stella-steps__trigger {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: 0;
  border: none;
  border-radius: var(--radius-md);
  background: none;
  color: inherit;
  font: inherit;
  text-align: left;
}

button.stella-steps__trigger {
  cursor: pointer;
}

button.stella-steps__trigger:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-steps__marker {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: 1px solid var(--step-color);
  border-radius: var(--radius-full);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.stella-steps__text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.stella-steps__title {
  font-size: var(--font-size-body);
  color: var(--color-text-tertiary);
  white-space: nowrap;
}

.stella-steps__description {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.stella-steps__line {
  flex: 1;
  height: 1px;
  min-width: var(--spacing-lg);
  background: var(--color-border-light);
}

/* 当前步：青字 + 青色 1px 圆环（线条角色） */
.stella-steps__item.is-process .stella-steps__marker {
  border-color: var(--color-primary-cyan);
  color: var(--color-primary-cyan);
}

.stella-steps__item.is-process .stella-steps__title {
  color: var(--color-primary-cyan);
  font-weight: var(--font-weight-medium);
}

/* 已完成：紫色实心圆 + 对勾（填充角色） */
.stella-steps__item.is-finish .stella-steps__marker {
  border-color: var(--color-primary-purple);
  background: var(--color-primary-purple);
  color: var(--color-text-primary);
}

.stella-steps__item.is-finish .stella-steps__title {
  color: var(--color-text-secondary);
}

.stella-steps__item.is-finish button.stella-steps__trigger:hover .stella-steps__title {
  color: var(--color-text-primary);
}

.stella-steps__item.is-error .stella-steps__marker {
  border-color: var(--color-error);
  color: var(--color-error);
}

.stella-steps__item.is-error .stella-steps__title {
  color: var(--color-error);
}
</style>
