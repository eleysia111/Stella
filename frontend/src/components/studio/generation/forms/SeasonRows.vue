<template>
  <div class="sf-stack">
    <p class="sf-hint">
      把 1–12 月分成几个季节，每个月只能属于一个季节，12 个月都要分到。
      <span v-if="missing.length" class="sf-count is-off">还没分到的月份：{{ missing.join('、') }} 月</span>
    </p>
    <RowCard
      v-for="(row, index) in rows"
      :key="index"
      :title="str(row.name) || `第 ${index + 1} 个季节`"
      :disabled="disabled"
      @remove="remove(index)"
    >
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">名称</span>
          <StellaInput :model-value="str(row.name)" :maxlength="LIMITS.seasonName" placeholder="例如：梅雨" :disabled="disabled" aria-label="季节名称" @update:model-value="value => set(index, { name: String(value ?? '') })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">包含的月份</span>
          <StellaSelect :model-value="monthsOf(row)" :options="MONTH_OPTIONS" multiple :disabled="disabled" placeholder="选月份" aria-label="季节包含的月份" @update:model-value="value => set(index, { months: sortedMonths(value) })" />
        </label>
      </div>
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">冷暖（可空，0 最冷，1 最热）</span>
          <StellaInputNumber :model-value="num(row.warmth)" :min="0" :max="1" :step="0.1" :precision="1" :disabled="disabled" aria-label="季节冷暖" @update:model-value="value => setWarmth(index, value)" />
        </label>
        <label class="sf-field">
          <span class="sf-label">备注（可空）</span>
          <StellaInput :model-value="str(row.note)" :maxlength="LIMITS.seasonNote" :disabled="disabled" aria-label="季节备注" @update:model-value="value => set(index, { note: String(value ?? '') })" />
        </label>
      </div>
    </RowCard>
    <p v-if="!rows.length" class="sf-hint">还没有季节，至少要有一个。</p>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= LIMITS.seasons[1]" @click="emit('update:modelValue', [...rows, newSeason()])">添加季节</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaInput, StellaInputNumber, StellaSelect } from '@/components/ui'
import { asRows, LIMITS, newSeason, num, str } from '@/utils/generationForms'
import RowCard from './RowCard.vue'

/** 第 6 步「季节」：名称 + 月份多选；季节名会被天气比例、活动和物理约束引用 */
const props = withDefaults(defineProps<{ modelValue: unknown; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const MONTH_OPTIONS = Array.from({ length: 12 }, (_, i) => ({ value: i + 1, label: `${i + 1} 月` }))

const rows = computed(() => asRows(props.modelValue))
const monthsOf = (row: Record<string, unknown>) => (Array.isArray(row.months) ? row.months.filter((m): m is number => typeof m === 'number') : [])
const sortedMonths = (value: unknown) => (Array.isArray(value) ? value.map(Number).filter(Number.isInteger).sort((a, b) => a - b) : [])
const missing = computed(() => {
  const used = new Set(rows.value.flatMap(monthsOf))
  return rows.value.length ? MONTH_OPTIONS.map(item => item.value).filter(month => !used.has(month)) : []
})

function set(index: number, patch: Record<string, unknown>) {
  emit('update:modelValue', rows.value.map((row, i) => {
    if (i !== index) return row
    const next = { ...row, ...patch }
    // 备注清空就去掉，后端对空备注直接丢弃，省得「改过」判断被它干扰
    if ('note' in patch && !String(patch.note).trim()) delete next.note
    return next
  }))
}

function setWarmth(index: number, value: number | null | undefined) {
  emit('update:modelValue', rows.value.map((row, i) => {
    if (i !== index) return row
    const { warmth: _old, ...rest } = row
    return typeof value === 'number' ? { ...rest, warmth: value } : rest
  }))
}

function remove(index: number) {
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
