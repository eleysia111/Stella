<template>
  <dl class="stella-key-value" :style="{ '--kv-columns': columns }">
    <div v-for="item in items" :key="item.label" class="stella-key-value__item">
      <dt class="stella-key-value__label">{{ item.label }}</dt>
      <dd class="stella-key-value__value">
        <span :class="{ 'stella-key-value__mono': item.mono }">{{ display(item.value) }}</span>
        <StellaIconButton
          v-if="item.copyable && item.value !== null && item.value !== undefined && item.value !== ''"
          :icon="DocumentCopy"
          :label="`复制${item.label}`"
          size="sm"
          @click="copy(item)"
        />
      </dd>
    </div>
  </dl>
</template>

<script setup lang="ts">
import { DocumentCopy } from '@element-plus/icons-vue'
import StellaIconButton from './StellaIconButton.vue'
import { feedback } from './feedback'

export interface StellaKeyValueItem {
  label: string
  value: string | number | boolean | null | undefined
  mono?: boolean
  copyable?: boolean
}

/** 诊断信息、角色元数据。空值显示「—」而不是空白，避免误读成「已加载但为空字符串」。 */
withDefaults(defineProps<{ items: StellaKeyValueItem[]; columns?: number }>(), { columns: 1 })

function display(value: StellaKeyValueItem['value']) {
  if (value === null || value === undefined || value === '') return '—'
  return String(value)
}

async function copy(item: StellaKeyValueItem) {
  try {
    await navigator.clipboard.writeText(String(item.value))
    feedback.success(`已复制${item.label}`)
  } catch (error) {
    feedback.error(`复制失败：${error instanceof Error ? error.message : String(error)}`)
  }
}
</script>

<style scoped>
.stella-key-value {
  display: grid;
  grid-template-columns: repeat(var(--kv-columns), minmax(0, 1fr));
  gap: var(--spacing-md) var(--spacing-xl);
  margin: 0;
}

.stella-key-value__item {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.stella-key-value__label {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.stella-key-value__value {
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
  margin: 0;
  color: var(--color-text-primary);
  word-break: break-all;
}

.stella-key-value__mono {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-code);
}
</style>
