<template>
  <span class="stella-status-light" :class="`stella-status-light--${status}`">
    <span class="stella-status-light__dot" aria-hidden="true" />
    <span class="stella-status-light__label">{{ label }}</span>
    <span v-if="detail" class="stella-status-light__detail">{{ detail }}</span>
  </span>
</template>

<script setup lang="ts">
/** 8px 实心圆点 + 文字；状态不能只靠颜色表达，所以 label 必填；禁止用 emoji 代替圆点。 */
withDefaults(
  defineProps<{
    status: 'ok' | 'warn' | 'error' | 'offline' | 'unknown'
    label: string
    detail?: string
  }>(),
  { detail: '' }
)
</script>

<style scoped>
.stella-status-light {
  --light-color: var(--color-text-tertiary);
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}

.stella-status-light--ok { --light-color: var(--color-success); }
.stella-status-light--warn { --light-color: var(--color-warning); }
.stella-status-light--error { --light-color: var(--color-error); }

.stella-status-light__dot {
  width: 8px;
  height: 8px;
  flex-shrink: 0;
  border-radius: var(--radius-full);
  background: var(--light-color);
}

/* B2 §3.4：只有「正常 / 运行中」的绿点带一圈很淡的光晕 */
.stella-status-light--ok .stella-status-light__dot {
  box-shadow: 0 0 6px rgba(34, 197, 94, 0.55);
}

.stella-status-light__label {
  color: var(--color-text-primary);
}

.stella-status-light__detail {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}
</style>
