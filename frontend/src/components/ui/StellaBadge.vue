<template>
  <span class="stella-badge" :class="[`stella-badge--${size}`, toneClass]">{{ text }}</span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { StellaLayer, StellaStatus } from './shared'

/**
 * 胶囊：1px 边框 + 同色文字；状态与层级标签加极浅同色底（DESIGN.md §5.3，参考 sakura）。
 * layer 与 status 互斥（类型上用联合约束）；--color-layer-* 只允许出现在这里。
 */
type BadgeProps = { text: string; size?: 'sm' | 'md' } & (
  | { layer: StellaLayer; status?: never; tone?: never }
  | { status: StellaStatus; layer?: never; tone?: never }
  | { tone?: 'neutral'; layer?: never; status?: never }
)

const props = withDefaults(defineProps<BadgeProps>(), { size: 'sm' })

const toneClass = computed(() => {
  if (props.layer) return `stella-badge--layer-${props.layer.replace('_', '-')}`
  if (props.status) return `stella-badge--status-${props.status}`
  return 'stella-badge--neutral'
})
</script>

<style scoped>
.stella-badge {
  display: inline-flex;
  align-items: center;
  border: 1px solid currentColor;
  border-radius: var(--radius-full);
  background: transparent;
  font-weight: var(--font-weight-medium);
  line-height: var(--line-height-normal);
  white-space: nowrap;
}

.stella-badge--sm {
  min-height: 22px;
  padding: 0 var(--spacing-sm);
  font-size: var(--font-size-small);
}

.stella-badge--md {
  padding: var(--spacing-xs) var(--spacing-md);
  font-size: var(--font-size-body);
}

.stella-badge--neutral {
  color: var(--color-text-secondary);
  border-color: var(--color-border);
}

.stella-badge--layer-episodic { --badge-tone: var(--color-layer-episodic); }
.stella-badge--layer-semantic { --badge-tone: var(--color-layer-semantic); }
.stella-badge--layer-core-profile { --badge-tone: var(--color-layer-core-profile); }
.stella-badge--layer-event { --badge-tone: var(--color-layer-event); }
.stella-badge--layer-belief { --badge-tone: var(--color-layer-belief); }
.stella-badge--layer-procedural { --badge-tone: var(--color-layer-procedural); }

.stella-badge--status-success { --badge-tone: var(--color-success); }
.stella-badge--status-warning { --badge-tone: var(--color-warning); }
.stella-badge--status-error { --badge-tone: var(--color-error); }
.stella-badge--status-info { --badge-tone: var(--color-info); }

[class*='stella-badge--layer-'],
[class*='stella-badge--status-'] {
  color: var(--badge-tone);
  border-color: color-mix(in srgb, var(--badge-tone) 45%, transparent);
  background: color-mix(in srgb, var(--badge-tone) 7%, white);
  /* B2 §3.4：冷银镶边胶囊，顶边 1px 高光（契约里的 10%→4% 微渐变为守住 ≤ 2 种渐变改为实底） */
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.75);
}
</style>
