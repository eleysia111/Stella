<template>
  <ElPagination
    class="stella-pagination"
    :current-page="page"
    :page-size="pageSize"
    :total="total"
    :page-sizes="pageSizes"
    :disabled="disabled"
    layout="total, prev, pager, next, sizes"
    background
    @update:current-page="emit('update:page', $event)"
    @update:page-size="emit('update:pageSize', $event)"
  />
</template>

<script setup lang="ts">
import { ElPagination } from 'element-plus'

/** 固定 layout；当前页紫色实心。配合服务端分页使用，翻页由调用方重新请求。 */
withDefaults(
  defineProps<{ page: number; pageSize: number; total: number; pageSizes?: number[]; disabled?: boolean }>(),
  { pageSizes: () => [20, 50, 100], disabled: false }
)

const emit = defineEmits<{ 'update:page': [value: number]; 'update:pageSize': [value: number] }>()
</script>

<style scoped>
.stella-pagination {
  --el-pagination-text-color: var(--color-text-tertiary);
  --el-pagination-button-color: var(--color-text-secondary);
  --el-pagination-button-bg-color: var(--color-bg-tertiary);
  --el-pagination-button-disabled-bg-color: var(--color-bg-tertiary);
  --el-pagination-button-disabled-color: var(--color-text-tertiary);
  --el-pagination-hover-color: var(--color-primary-cyan);
  --el-pagination-border-radius: var(--radius-full);
  --el-color-primary: var(--color-primary-purple);
}

.stella-pagination :deep(.el-pager li.is-active) {
  color: var(--color-text-primary);
}

.stella-pagination.is-disabled {
  opacity: 0.4;
}

.stella-pagination :deep(button:focus-visible),
.stella-pagination :deep(.el-pager li:focus-visible) {
  outline: var(--focus-ring);
  outline-offset: 2px;
}
</style>
