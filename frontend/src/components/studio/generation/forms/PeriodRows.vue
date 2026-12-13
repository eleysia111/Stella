<template>
  <div class="sf-stack">
    <p class="sf-hint">一段时间里的特殊安排，例如暑假、考试周。最多 {{ LIMITS.periods }} 个，可以不写。日期可以写固定的起止（开始晚于结束就是跨年），也可以写成「起算日前后几天」。</p>
    <RowCard
      v-for="(row, index) in rows"
      :key="index"
      :title="str(row.name) || `第 ${index + 1} 个特殊时期`"
      :disabled="disabled"
      @remove="remove(index)"
    >
      <div class="sf-grid sf-grid--3">
        <label class="sf-field">
          <span class="sf-label">名称</span>
          <StellaInput :model-value="str(row.name)" :maxlength="LIMITS.periodName" placeholder="例如：暑假" :disabled="disabled" aria-label="特殊时期名称" @update:model-value="value => set(index, { name: String(value ?? '') })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">这段时间算什么日子</span>
          <StellaSelect :model-value="str(row.day_kind)" :options="dayKindOptions" :disabled="disabled" aria-label="日子类型" @update:model-value="value => set(index, { day_kind: value })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">日期写法</span>
          <StellaSelect :model-value="modeOf(row)" :options="MODES" :disabled="disabled" aria-label="日期写法" @update:model-value="value => setMode(index, String(value))" />
        </label>
      </div>

      <div v-if="modeOf(row) === 'calendar'" class="sf-inline">
        <span class="sf-hint">从</span>
        <MonthDayField :model-value="asRecord(row.calendar).start" label="开始日期" :disabled="disabled" @update:model-value="value => setCalendar(index, 'start', value)" />
        <span class="sf-hint">到</span>
        <MonthDayField :model-value="asRecord(row.calendar).end" label="结束日期" :disabled="disabled" @update:model-value="value => setCalendar(index, 'end', value)" />
        <template v-if="isCrossYear(row.calendar)">
          <StellaBadge status="info">跨年</StellaBadge>
          <span class="sf-hint">结束日期在第二年，例如寒假 12 月 20 日到次年 2 月 15 日</span>
        </template>
      </div>
      <div v-else class="sf-inline">
        <span class="sf-hint">起算日的第</span>
        <StellaInputNumber :model-value="offsetOf(row)[0]" :min="LIMITS.offset[0]" :max="LIMITS.offset[1]" :precision="0" :disabled="disabled" aria-label="开始偏移天数" @update:model-value="value => setOffset(index, 0, value)" />
        <span class="sf-hint">天到第</span>
        <StellaInputNumber :model-value="offsetOf(row)[1]" :min="LIMITS.offset[0]" :max="LIMITS.offset[1]" :precision="0" :disabled="disabled" aria-label="结束偏移天数" @update:model-value="value => setOffset(index, 1, value)" />
        <span class="sf-hint">天（负数是起算日之前，{{ LIMITS.offset[0] }} 到 {{ LIMITS.offset[1] }}）</span>
      </div>

      <div class="sf-field">
        <span class="sf-label">这段时间她会做的事</span>
        <ActivityRows :model-value="row.activities" :refs="refs" :count="LIMITS.periodActivities" :disabled="disabled" @update:model-value="value => set(index, { activities: value })" />
      </div>
    </RowCard>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= LIMITS.periods" @click="emit('update:modelValue', [...rows, newPeriod()])">添加特殊时期</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaBadge, StellaButton, StellaInput, StellaInputNumber, StellaSelect } from '@/components/ui'
import { asRecord, asRows, DAY_KINDS, isCrossYear, LIMITS, newPeriod, num, str, type WorldRefs } from '@/utils/generationForms'
import { valueLabel } from '../labels'
import ActivityRows from './ActivityRows.vue'
import MonthDayField from './MonthDayField.vue'
import RowCard from './RowCard.vue'

/**
 * 第 8 步「特殊时期」：calendar {start, end}（固定起止）和 offset [起, 止]（相对起算日）二选一，
 * 与后端一致；固定起止允许开始晚于结束，表示跨年（D12）；用了相对写法时，这一步还要填「起算日」（anchor）。
 */
const props = withDefaults(defineProps<{ modelValue: unknown; refs: WorldRefs; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const MODES = [
  { value: 'calendar', label: '固定的起止日期' },
  { value: 'offset', label: '起算日前后几天' }
]
const dayKindOptions = DAY_KINDS.map(value => ({ value, label: valueLabel(value) }))

const rows = computed(() => asRows(props.modelValue))
const modeOf = (row: Record<string, unknown>) => ('offset' in row ? 'offset' : 'calendar')
const offsetOf = (row: Record<string, unknown>): [number | null, number | null] => {
  const pair = Array.isArray(row.offset) ? row.offset : []
  return [num(pair[0]), num(pair[1])]
}

function set(index: number, patch: Record<string, unknown>) {
  emit('update:modelValue', rows.value.map((row, i) => (i === index ? { ...row, ...patch } : row)))
}

function setMode(index: number, mode: string) {
  emit('update:modelValue', rows.value.map((row, i) => {
    if (i !== index) return row
    const { calendar: _calendar, offset: _offset, ...rest } = row
    return mode === 'offset'
      ? { ...rest, offset: [-3, 0] }
      : { ...rest, calendar: { start: { month: 7, day: 20 }, end: { month: 8, day: 31 } } }
  }))
}

function setCalendar(index: number, part: 'start' | 'end', value: unknown) {
  set(index, { calendar: { ...asRecord(rows.value[index].calendar), [part]: value } })
}

function setOffset(index: number, part: 0 | 1, value: number | null | undefined) {
  const pair = [...offsetOf(rows.value[index])]
  pair[part] = typeof value === 'number' ? value : 0
  set(index, { offset: pair })
}

function remove(index: number) {
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
