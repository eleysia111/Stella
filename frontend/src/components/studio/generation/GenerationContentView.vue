<template>
  <dl class="generation-content" :class="{ 'generation-content--nested': nested, 'generation-content--stacked': stacked }">
    <template v-for="[key, value] in entries" :key="key">
      <dt class="generation-content__label">{{ fieldLabel(key) }}</dt>
      <dd class="generation-content__value">
        <p v-if="isText(value)" class="generation-content__text">{{ displayValue(value) }}</p>
        <ul v-else-if="isTextList(value)" class="generation-content__list">
          <li v-for="(item, index) in value" :key="index">{{ displayValue(item) }}</li>
        </ul>
        <StellaTable
          v-else-if="isRowList(value)"
          :data="tableRows(value)"
          :columns="tableColumns(value)"
          empty-text="没有条目"
        />
        <GenerationContentView v-else-if="isRecord(value)" :content="value" nested :stacked="stacked" />
        <p v-else class="generation-content__text">{{ displayValue(value) }}</p>
      </dd>
    </template>
  </dl>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaTable, type StellaTableColumn } from '@/components/ui'
import { displayValue, fieldLabel } from './labels'

/**
 * 候选或已采纳内容的可读视图。按值的形状渲染：文字 → 段落，文字列表 → 列表，
 * 对象列表（地点、活动、节日、人物）→ 表格，对象 → 嵌套的字段表。不按步骤写死字段，字段以服务端为准。
 * stacked：字段名在上、值在下，给窄栏（工坊编辑区旁的候选栏）用，嵌套层一起上下排。
 */
defineOptions({ name: 'GenerationContentView' })

const props = withDefaults(defineProps<{ content: Record<string, unknown>; nested?: boolean; stacked?: boolean }>(), { nested: false, stacked: false })

/** 内部标识（id）不给用户看；空值不占位 */
const entries = computed(() =>
  Object.entries(props.content).filter(([key, value]) => key !== 'id' && !(Array.isArray(value) && value.length === 0) && value !== '')
)

const isRecord = (value: unknown): value is Record<string, unknown> => Boolean(value) && typeof value === 'object' && !Array.isArray(value)
/** 纯数字数组（如字数与条数上限 [15, 3]）按一行显示，不拆成列表 */
const isText = (value: unknown) =>
  typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'
  || (Array.isArray(value) && value.length > 0 && value.every(item => typeof item === 'number'))
const isTextList = (value: unknown): value is unknown[] => Array.isArray(value) && value.every(item => !isRecord(item))
const isRowList = (value: unknown): value is Record<string, unknown>[] => Array.isArray(value) && value.every(isRecord)

function tableColumns(rows: Record<string, unknown>[]): StellaTableColumn[] {
  const keys = [...new Set(rows.flatMap(row => Object.keys(row)))].filter(key => key !== 'id')
  return keys.map(key => ({ prop: key, label: fieldLabel(key), minWidth: key === 'material' || key === 'description' ? 200 : 96 }))
}

function tableRows(rows: Record<string, unknown>[]) {
  return rows.map(row => Object.fromEntries(Object.entries(row).map(([key, value]) => [key, displayValue(value)])))
}
</script>

<style scoped>
.generation-content {
  display: grid;
  grid-template-columns: minmax(96px, max-content) 1fr;
  gap: var(--spacing-sm) var(--spacing-md);
  margin: 0;
}

.generation-content--stacked {
  grid-template-columns: minmax(0, 1fr);
  row-gap: var(--spacing-xs);
}

.generation-content--stacked .generation-content__value + .generation-content__label {
  margin-top: var(--spacing-sm);
}

.generation-content--nested {
  padding: var(--spacing-sm) var(--spacing-md);
  border-left: 2px solid var(--color-border-light);
}

.generation-content__label {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  line-height: var(--line-height-relaxed);
}

.generation-content__value {
  min-width: 0;
  margin: 0;
}

.generation-content__text {
  margin: 0;
  color: var(--color-text-primary);
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
}

.generation-content__list {
  margin: 0;
  padding-left: var(--spacing-lg);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-primary);
}
</style>
