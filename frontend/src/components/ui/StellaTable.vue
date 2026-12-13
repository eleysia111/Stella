<template>
  <div class="stella-table">
    <ElTable
      v-loading="loading"
      :data="data"
      :row-key="rowKey"
      element-loading-text="加载中"
      element-loading-background="var(--overlay-mask)"
      @row-click="(row: Row) => emit('row-click', row)"
    >
      <ElTableColumn
        v-for="column in columns"
        :key="column.prop"
        :prop="column.prop"
        :label="column.label"
        :width="column.width"
        :min-width="column.minWidth"
        :align="column.align ?? 'left'"
        :show-overflow-tooltip="column.ellipsis ?? false"
      >
        <template #default="{ row }">
          <slot :name="`cell-${column.prop}`" :row="row">
            <span :class="{ 'stella-table__mono': column.mono }">{{ row[column.prop] ?? '—' }}</span>
          </slot>
        </template>
      </ElTableColumn>
      <template #empty>
        <slot name="empty">
          <StellaEmpty size="sm" :title="loading ? '加载中' : emptyText" />
        </slot>
      </template>
    </ElTable>
  </div>
</template>

<script setup lang="ts">
import { ElTable, ElTableColumn, vLoading } from 'element-plus'
import StellaEmpty from './StellaEmpty.vue'

type Row = Record<string, unknown>

export interface StellaTableColumn {
  prop: string
  label: string
  width?: string | number
  minWidth?: string | number
  align?: 'left' | 'center' | 'right'
  mono?: boolean
  ellipsis?: boolean
}

/** 实色 --color-bg-secondary，不加毛玻璃；单元格可用 `cell-<prop>` 插槽自定义。 */
withDefaults(
  defineProps<{
    data: Row[]
    columns: StellaTableColumn[]
    loading?: boolean
    rowKey?: string
    emptyText?: string
  }>(),
  { loading: false, rowKey: undefined, emptyText: '暂无数据' }
)

const emit = defineEmits<{ 'row-click': [row: Row] }>()
</script>

<style scoped>
.stella-table {
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.stella-table :deep(.el-table) {
  --el-table-bg-color: var(--color-bg-secondary);
  --el-table-tr-bg-color: var(--color-bg-secondary);
  --el-table-header-bg-color: var(--color-bg-tertiary);
  --el-table-header-text-color: var(--color-text-secondary);
  --el-table-text-color: var(--color-text-primary);
  --el-table-row-hover-bg-color: var(--color-bg-hover);
  --el-table-border-color: var(--color-border-light);
  --el-table-current-row-bg-color: var(--color-bg-hover);
}

.stella-table :deep(.el-table th.el-table__cell) {
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-medium);
}

.stella-table :deep(.el-table__inner-wrapper::before) {
  display: none;
}

.stella-table__mono {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-code);
}
</style>
