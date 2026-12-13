<template>
  <section class="row-card" :aria-label="title">
    <header class="row-card__head">
      <span class="row-card__title">{{ title }}</span>
      <StellaButton v-if="removable" variant="text" size="sm" :disabled="disabled" @click="emit('remove')">移除</StellaButton>
    </header>
    <div class="row-card__body">
      <slot />
    </div>
  </section>
</template>

<script setup lang="ts">
import { StellaButton } from '@/components/ui'

/** 结构化字段里的一行（一个地点、一条活动……）：标题 + 移除 + 表单内容 */
withDefaults(defineProps<{ title: string; removable?: boolean; disabled?: boolean }>(), { removable: true, disabled: false })
const emit = defineEmits<{ remove: [] }>()
</script>

<style scoped>
.row-card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding: var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  background: var(--color-bg-tertiary);
}

.row-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.row-card__title {
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.row-card__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}
</style>
