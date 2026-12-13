<template>
  <div v-if="open" class="stella-alert" :class="`stella-alert--${type}`" :role="type === 'error' ? 'alert' : 'status'">
    <ElIcon class="stella-alert__icon" aria-hidden="true"><component :is="ICONS[type]" /></ElIcon>
    <div class="stella-alert__content">
      <p class="stella-alert__title">{{ title }}</p>
      <p v-if="description || $slots.default" class="stella-alert__description">
        <slot>{{ description }}</slot>
      </p>
    </div>
    <div v-if="$slots.actions" class="stella-alert__actions">
      <slot name="actions" />
    </div>
    <StellaIconButton v-if="closable" :icon="Close" label="关闭提示" size="sm" @click="close" />
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { ElIcon } from 'element-plus'
import { CircleCheck, CircleClose, Close, InfoFilled, WarningFilled } from '@element-plus/icons-vue'
import StellaIconButton from './StellaIconButton.vue'
import type { StellaStatus } from './shared'

/**
 * 自研而非 ElAlert：ElAlert 的浅色块填充与「1px 状态色边框 + 极淡底色」的裁决冲突，
 * 改它的结构比重写一个更费劲。只做行内或页面顶部提示。
 */
withDefaults(
  defineProps<{ type?: StellaStatus; title: string; description?: string; closable?: boolean }>(),
  { type: 'info', description: '', closable: false }
)

const emit = defineEmits<{ close: [] }>()

const ICONS = { success: CircleCheck, warning: WarningFilled, error: CircleClose, info: InfoFilled }
const open = ref(true)

function close() {
  open.value = false
  emit('close')
}
</script>

<style scoped>
.stella-alert {
  --alert-color: var(--color-info);
  display: flex;
  align-items: flex-start;
  gap: var(--spacing-sm);
  padding: var(--spacing-md) var(--spacing-lg);
  border: 1px solid var(--alert-color);
  border-radius: var(--radius-md);
  background: color-mix(in srgb, var(--alert-color) 8%, transparent);
}

.stella-alert--success { --alert-color: var(--color-success); }
.stella-alert--warning { --alert-color: var(--color-warning); }
.stella-alert--error { --alert-color: var(--color-error); }
.stella-alert--info { --alert-color: var(--color-info); }

.stella-alert__icon {
  margin-top: var(--spacing-xs);
  color: var(--alert-color);
}

.stella-alert__content {
  flex: 1;
  min-width: 0;
}

.stella-alert__actions {
  display: flex;
  flex-shrink: 0;
  gap: var(--spacing-sm);
  align-self: center;
}

.stella-alert__title {
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.stella-alert__description {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
