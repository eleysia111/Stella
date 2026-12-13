<template>
  <div class="stella-empty" :class="`stella-empty--${size}`" role="status">
    <img
      v-if="illustration && size === 'md'"
      :src="`/art/empty_state_${illustration}.webp`"
      alt=""
      aria-hidden="true"
      class="stella-empty__illustration"
    />
    <p class="stella-empty__title">{{ title }}</p>
    <p v-if="description" class="stella-empty__description">{{ description }}</p>
    <slot name="action" />
  </div>
</template>

<script setup lang="ts">
/** 由 components/common/EmptyState.vue 迁入。插画可选，sm 尺寸（下拉、表格内）不显示插画。 */
withDefaults(
  defineProps<{
    title: string
    description?: string
    size?: 'sm' | 'md'
    illustration?: 'memory' | 'contacts' | 'role' | 'search' | 'data'
  }>(),
  { description: '', size: 'md', illustration: undefined }
)
</script>

<style scoped>
.stella-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
}

.stella-empty--md {
  gap: var(--spacing-lg);
  padding: var(--spacing-3xl);
}

.stella-empty--sm {
  gap: var(--spacing-xs);
  padding: var(--spacing-lg);
}

.stella-empty__illustration {
  width: 240px;
  height: 240px;
  object-fit: contain;
  opacity: 0.9;
}

.stella-empty__title {
  margin: 0;
  color: var(--color-text-primary);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
}

.stella-empty--md .stella-empty__title {
  font-size: var(--font-size-title);
}

.stella-empty--sm .stella-empty__title {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-secondary);
}

.stella-empty__description {
  margin: 0;
  max-width: 400px;
  color: var(--color-text-tertiary);
  line-height: var(--line-height-normal);
}

.stella-empty--md .stella-empty__description {
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}

.stella-empty--sm .stella-empty__description {
  font-size: var(--font-size-small);
}
</style>
