<template>
  <span class="stella-spinner" role="status" :aria-label="label">
    <ElIcon class="animate-spin" :size="SIZES[size]" aria-hidden="true"><Loading /></ElIcon>
    <span v-if="showLabel" class="stella-spinner__label">{{ label }}</span>
  </span>
</template>

<script setup lang="ts">
import { ElIcon } from 'element-plus'
import { Loading } from '@element-plus/icons-vue'
import type { StellaSize } from './shared'

/** 旋转只在加载期间存在，属于加载指示不算装饰；reduced-motion 由 main.css 全局关闭。 */
withDefaults(defineProps<{ size?: StellaSize; label?: string; showLabel?: boolean }>(), {
  size: 'md',
  label: '加载中',
  showLabel: false
})

const SIZES = { sm: 14, md: 16, lg: 24 }
</script>

<style scoped>
.stella-spinner {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-primary-cyan);
}

.stella-spinner__label {
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}
</style>
