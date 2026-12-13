<template>
  <ElSkeleton class="stella-skeleton" :rows="rows" :loading="loading" :animated="false">
    <template #default>
      <slot />
    </template>
  </ElSkeleton>
</template>

<script setup lang="ts">
import { ElSkeleton } from 'element-plus'

/** 静态底色，关闭 animated：全站循环装饰额度不给积木（积木规范 §3.4）。 */
withDefaults(defineProps<{ rows?: number; loading?: boolean }>(), { rows: 3, loading: true })
</script>

<style scoped>
.stella-skeleton {
  --el-skeleton-color: var(--color-bg-tertiary);
}

.stella-skeleton :deep(.el-skeleton__item) {
  border-radius: var(--radius-sm);
}
</style>
