<template>
  <!-- G30：B2 对照用的按钮矩阵（6 种 × 3 尺寸 × 默认 / 禁用 / 加载中）；悬停和按下请用鼠标实际触发 -->
  <div class="button-matrix" role="table" aria-label="按钮矩阵">
    <div class="button-matrix__row button-matrix__row--head" role="row">
      <span role="columnheader">variant</span>
      <span v-for="column in COLUMNS" :key="column.key" role="columnheader">{{ column.label }}</span>
    </div>
    <div v-for="variant in VARIANTS" :key="variant" class="button-matrix__row" role="row">
      <span class="button-matrix__name" role="rowheader">{{ variant }}</span>
      <div v-for="column in COLUMNS" :key="column.key" class="button-matrix__cell" role="cell">
        <StellaButton
          :variant="variant"
          :size="column.size"
          :disabled="column.state === 'disabled'"
          :loading="column.state === 'loading'"
        >
          {{ column.state === 'loading' ? '保存中' : '保存' }}
        </StellaButton>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { StellaButton } from '@/components/ui'
import type { StellaButtonVariant, StellaSize } from '@/components/ui/shared'

const VARIANTS: StellaButtonVariant[] = ['primary', 'secondary', 'assist', 'danger', 'ghost', 'text']
const SIZES: StellaSize[] = ['sm', 'md', 'lg']
const STATES = [
  { state: 'default', label: '默认' },
  { state: 'disabled', label: '禁用' },
  { state: 'loading', label: '加载中' }
] as const
const COLUMNS = STATES.flatMap(({ state, label }) =>
  SIZES.map(size => ({ key: `${state}-${size}`, state, size, label: `${label} ${size}` }))
)
</script>

<style scoped>
.button-matrix {
  display: grid;
  gap: var(--spacing-sm);
  overflow-x: auto;
}

.button-matrix__row {
  display: grid;
  grid-template-columns: 88px repeat(9, minmax(96px, 1fr));
  align-items: center;
  gap: var(--spacing-sm);
}

.button-matrix__row--head {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.button-matrix__name {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}
</style>
