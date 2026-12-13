<template>
  <ElButton
    class="stella-button"
    :class="[`stella-button--${variant}`, `stella-button--size-${size}`]"
    :size="ELEMENT_SIZE[size]"
    :loading="loading"
    :disabled="disabled"
    :icon="icon"
    :native-type="nativeType"
    @click="emit('click', $event)"
  >
    <slot />
  </ElButton>
</template>

<script setup lang="ts">
import { ElButton } from 'element-plus'
import { ELEMENT_SIZE, type StellaButtonVariant, type StellaIcon, type StellaSize } from './shared'

withDefaults(
  defineProps<{
    variant?: StellaButtonVariant
    size?: StellaSize
    loading?: boolean
    disabled?: boolean
    icon?: StellaIcon
    nativeType?: 'button' | 'submit' | 'reset'
  }>(),
  { variant: 'secondary', size: 'md', loading: false, disabled: false, icon: undefined, nativeType: 'button' }
)

const emit = defineEmits<{ click: [event: MouseEvent] }>()
</script>

<style scoped>
/*
 * 主题 B2 蓝白釉面（DESIGN.md §5.1，契约 docs/DESIGN-REFRESH-BRICKS-CONTRACT-DRAFT.md §3.1）：
 * 圆角矩形；主按钮天蓝 135° 釉面渐变 + 顶边 1px 高光；次按钮冷银、辅助按钮冰蓝、危险按钮绯红浅底，都是实底。
 * 颜色走 Element 的 --el-button-* 变量；主按钮的渐变写在 background-image 上（--el-button-bg-color 只能是纯色）。
 * 悬停提亮 + 上移 1px，按下缩到 0.97；阴影 ≤ 2 层，没有外发光。
 */
.stella-button {
  --el-button-font-weight: var(--font-weight-semibold);
  --el-button-disabled-bg-color: var(--el-button-bg-color);
  --el-button-disabled-border-color: var(--el-button-border-color);
  --el-button-disabled-text-color: var(--el-button-text-color);
  border-radius: var(--radius-button);
  font-variant-numeric: tabular-nums;
  transition:
    transform var(--transition-normal) var(--easing-ease-out),
    box-shadow var(--transition-normal) var(--easing-ease-out),
    filter var(--transition-normal) var(--easing-ease-out),
    background-color var(--transition-normal) var(--easing-ease-out),
    border-color var(--transition-normal) var(--easing-ease-out),
    color var(--transition-normal) var(--easing-ease-out);
}

.stella-button--size-sm {
  height: var(--button-height-sm);
  padding: 0 var(--spacing-md);
}

.stella-button--size-md {
  height: var(--button-height-md);
  padding: 0 var(--spacing-lg);
}

.stella-button--size-lg {
  height: var(--button-height-lg);
  padding: 0 var(--spacing-xl);
  border-radius: var(--radius-button-lg);
}

.stella-button:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-button.is-disabled,
.stella-button.is-disabled:hover {
  opacity: 0.45;
  filter: saturate(0.5);
  cursor: not-allowed;
  box-shadow: none;
  transform: none;
}

/* ---------- 主按钮：天蓝釉面 ---------- */
.stella-button--primary {
  --el-button-bg-color: var(--brand-end);
  --el-button-border-color: var(--btn-primary-line);
  --el-button-text-color: var(--color-on-primary);
  --el-button-hover-bg-color: var(--brand-end);
  --el-button-hover-border-color: var(--btn-primary-line);
  --el-button-hover-text-color: var(--color-on-primary);
  --el-button-active-bg-color: var(--brand-end);
  --el-button-active-border-color: var(--btn-primary-line);
  --el-button-active-text-color: var(--color-on-primary);
  background-image: var(--btn-primary-bg);
  box-shadow: var(--btn-primary-shadow);
}

/* ---------- 次按钮：冷银实底 ---------- */
.stella-button--secondary {
  --el-button-bg-color: var(--btn-silver-bg);
  --el-button-border-color: var(--btn-silver-line);
  --el-button-text-color: var(--color-primary-ink);
  --el-button-hover-bg-color: var(--btn-silver-bg-hover);
  --el-button-hover-border-color: var(--btn-silver-line);
  --el-button-hover-text-color: var(--color-primary-ink);
  --el-button-active-bg-color: var(--btn-silver-bg);
  --el-button-active-border-color: var(--btn-silver-line);
  --el-button-active-text-color: var(--color-primary-ink);
  box-shadow: var(--btn-silver-shadow);
}

/* ---------- 辅助按钮：冰蓝实底（诊断、日志、复制这类辅助操作） ---------- */
.stella-button--assist {
  --el-button-bg-color: var(--btn-ice-bg);
  --el-button-border-color: var(--btn-ice-line);
  --el-button-text-color: var(--color-accent-ink);
  --el-button-hover-bg-color: var(--btn-ice-bg-hover);
  --el-button-hover-border-color: var(--btn-ice-line);
  --el-button-hover-text-color: var(--color-accent-ink);
  --el-button-active-bg-color: var(--btn-ice-bg);
  --el-button-active-border-color: var(--btn-ice-line);
  --el-button-active-text-color: var(--color-accent-ink);
  box-shadow: var(--btn-ice-shadow);
}

/* ---------- 危险按钮：绯红浅底 ---------- */
.stella-button--danger {
  --el-button-bg-color: var(--btn-danger-bg);
  --el-button-border-color: var(--btn-danger-line);
  --el-button-text-color: var(--btn-danger-ink);
  --el-button-hover-bg-color: var(--btn-danger-bg-hover);
  --el-button-hover-border-color: var(--btn-danger-line);
  --el-button-hover-text-color: var(--btn-danger-ink);
  --el-button-active-bg-color: var(--btn-danger-bg-hover);
  --el-button-active-border-color: var(--btn-danger-line);
  --el-button-active-text-color: var(--btn-danger-ink);
  box-shadow: var(--btn-danger-shadow);
}

/* 悬停：提亮 + 上移 1px；按下：缩到 0.97 + 内压阴影（有材质的四种共用） */
.stella-button--primary:not(.is-disabled):hover,
.stella-button--secondary:not(.is-disabled):hover,
.stella-button--assist:not(.is-disabled):hover,
.stella-button--danger:not(.is-disabled):hover {
  filter: brightness(1.05);
  transform: translateY(-1px);
}

.stella-button--primary:not(.is-disabled):hover {
  box-shadow: var(--btn-primary-shadow-hover);
}

.stella-button--primary:not(.is-disabled):active,
.stella-button--secondary:not(.is-disabled):active,
.stella-button--assist:not(.is-disabled):active,
.stella-button--danger:not(.is-disabled):active {
  filter: brightness(0.97);
  transform: scale(0.97);
  box-shadow: var(--btn-pressed-shadow);
}

/* ---------- 幽灵按钮：轻雾透明 ---------- */
.stella-button--ghost {
  --el-button-bg-color: transparent;
  --el-button-border-color: transparent;
  --el-button-text-color: var(--btn-ghost-ink);
  --el-button-hover-bg-color: var(--btn-ghost-hover-bg);
  --el-button-hover-border-color: transparent;
  --el-button-hover-text-color: var(--btn-ghost-ink);
  --el-button-active-bg-color: var(--btn-ghost-hover-bg);
  --el-button-active-border-color: transparent;
  --el-button-active-text-color: var(--btn-ghost-ink);
}

/* ---------- 文字按钮：只变颜色，悬停下划线 ---------- */
.stella-button--text {
  --el-button-bg-color: transparent;
  --el-button-border-color: transparent;
  --el-button-text-color: var(--color-primary-cyan);
  --el-button-hover-bg-color: transparent;
  --el-button-hover-border-color: transparent;
  --el-button-hover-text-color: var(--color-primary-pressed);
  --el-button-active-bg-color: transparent;
  --el-button-active-border-color: transparent;
  --el-button-active-text-color: var(--color-primary-pressed);
}

.stella-button--text:not(.is-disabled):hover {
  text-decoration: underline;
}

@media (prefers-reduced-motion: reduce) {
  .stella-button:not(.is-disabled):hover,
  .stella-button:not(.is-disabled):active {
    transform: none;
  }
}
</style>
