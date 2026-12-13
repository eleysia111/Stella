<template>
  <div class="sf-stack">
    <p class="sf-hint">她会过的节日，最多 {{ LIMITS.festivals }} 个，可以不写。每个节日至少要有 1 条当天会做的事。</p>
    <RowCard
      v-for="(row, index) in rows"
      :key="index"
      :title="str(row.name) || `第 ${index + 1} 个节日`"
      :disabled="disabled"
      @remove="remove(index)"
    >
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">名称</span>
          <StellaInput :model-value="str(row.name)" :maxlength="LIMITS.festivalName" placeholder="例如：夏日祭" :disabled="disabled" aria-label="节日名称" @update:model-value="value => set(index, { name: String(value ?? '') })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">日期怎么算</span>
          <StellaSelect :model-value="calendarType(row)" :options="CALENDAR_TYPES" :disabled="disabled" aria-label="日期类型" @update:model-value="value => setCalendarType(index, String(value))" />
        </label>
      </div>

      <!-- 按日期类型给对应的输入，不用手写结构 -->
      <div class="sf-inline">
        <template v-if="calendarType(row) === 'fixed_gregorian'">
          <span class="sf-hint">每年</span>
          <MonthDayField :model-value="calendarOf(row)" label="节日日期" :disabled="disabled" @update:model-value="value => setCalendar(index, value)" />
        </template>
        <template v-else-if="calendarType(row) === 'date_range'">
          <span class="sf-hint">每年</span>
          <StellaSelect :model-value="num(calendarOf(row).month) ?? 1" :options="MONTHS" :disabled="disabled" aria-label="月份" @update:model-value="value => setCalendar(index, { month: Number(value) })" />
          <StellaSelect :model-value="num(calendarOf(row).day_from) ?? 1" :options="DAYS" :disabled="disabled" aria-label="开始日" @update:model-value="value => setCalendar(index, { day_from: Number(value) })" />
          <span class="sf-hint">到</span>
          <StellaSelect :model-value="num(calendarOf(row).day_to) ?? 1" :options="DAYS" :disabled="disabled" aria-label="结束日" @update:model-value="value => setCalendar(index, { day_to: Number(value) })" />
        </template>
        <template v-else-if="calendarType(row) === 'nth_weekday'">
          <span class="sf-hint">每年</span>
          <StellaSelect :model-value="num(calendarOf(row).month) ?? 1" :options="MONTHS" :disabled="disabled" aria-label="月份" @update:model-value="value => setCalendar(index, { month: Number(value) })" />
          <span class="sf-hint">第</span>
          <StellaSelect :model-value="num(calendarOf(row).nth) ?? 1" :options="NTH" :disabled="disabled" aria-label="第几个" @update:model-value="value => setCalendar(index, { nth: Number(value) })" />
          <span class="sf-hint">个</span>
          <StellaSelect :model-value="weekdayOf(row)" :options="WEEKDAYS" :disabled="disabled" aria-label="星期几" @update:model-value="value => setCalendar(index, { weekday: Number(value) })" />
        </template>
        <label v-else-if="calendarType(row) === 'explicit_dates'" class="sf-field">
          <span class="sf-label">具体日期（一行一个，例如 2026-08-15）</span>
          <LinesInput :model-value="strList(calendarOf(row).dates)" :min-rows="1" :disabled="disabled" aria-label="具体日期" @update:model-value="value => setCalendar(index, { dates: value })" />
        </label>
      </div>

      <div class="sf-grid sf-grid--3">
        <label v-for="part in WINDOW_PARTS" :key="part.key" class="sf-field">
          <span class="sf-label">{{ part.label }}（{{ LIMITS.window[0] }}–{{ LIMITS.window[1] }} 天）</span>
          <StellaInputNumber :model-value="num(asRecord(row.window)[part.key]) ?? 0" :min="LIMITS.window[0]" :max="LIMITS.window[1]" :precision="0" :disabled="disabled" :aria-label="part.label" @update:model-value="value => setWindow(index, part.key, value)" />
        </label>
      </div>
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">备注（可空）</span>
          <StellaInput :model-value="str(row.note)" :maxlength="LIMITS.festivalNote" :disabled="disabled" aria-label="节日备注" @update:model-value="value => setNote(index, String(value ?? ''))" />
        </label>
        <div class="sf-field">
          <span class="sf-label">来源</span>
          <StellaSelect :model-value="str(row.provenance)" :options="provenanceOptions" :disabled="disabled" aria-label="节日来源" @update:model-value="value => set(index, { provenance: value })" />
        </div>
      </div>
      <StellaSwitch :model-value="row.optional === true" label="可有可无（有的年份可以不过）" :disabled="disabled" @update:model-value="value => set(index, { optional: value })" />

      <div class="sf-field">
        <span class="sf-label">这几天她会做的事</span>
        <ActivityRows :model-value="row.inject" :refs="refs" :count="LIMITS.inject" :disabled="disabled" @update:model-value="value => set(index, { inject: value })" />
      </div>
    </RowCard>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= LIMITS.festivals" @click="emit('update:modelValue', [...rows, newFestival()])">添加节日</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaInput, StellaInputNumber, StellaSelect, StellaSwitch } from '@/components/ui'
import { asRecord, asRows, LIMITS, newFestival, num, PROVENANCE, str, strList, type WorldRefs } from '@/utils/generationForms'
import { valueLabel } from '../labels'
import ActivityRows from './ActivityRows.vue'
import LinesInput from './LinesInput.vue'
import MonthDayField from './MonthDayField.vue'
import RowCard from './RowCard.vue'

/**
 * 第 8 步「节日」：名称、日期（四种算法用选择框切换）、前后几天、当天的活动。
 * 日期类型与后端 festival_calendar 一致：fixed_gregorian / date_range / nth_weekday / explicit_dates。
 */
const props = withDefaults(defineProps<{ modelValue: unknown; refs: WorldRefs; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const CALENDAR_TYPES = [
  { value: 'fixed_gregorian', label: '每年固定一天' },
  { value: 'date_range', label: '每年某月的几天' },
  { value: 'nth_weekday', label: '某月第几个星期几' },
  { value: 'explicit_dates', label: '指定的具体日期' }
]
const CALENDAR_DEFAULTS: Record<string, Record<string, unknown>> = {
  fixed_gregorian: { type: 'fixed_gregorian', month: 1, day: 1 },
  date_range: { type: 'date_range', month: 8, day_from: 1, day_to: 3 },
  nth_weekday: { type: 'nth_weekday', month: 1, weekday: 1, nth: 1 },
  explicit_dates: { type: 'explicit_dates', dates: [] }
}
const MONTHS = Array.from({ length: 12 }, (_, i) => ({ value: i + 1, label: `${i + 1} 月` }))
const DAYS = Array.from({ length: 31 }, (_, i) => ({ value: i + 1, label: `${i + 1} 日` }))
const NTH = Array.from({ length: 5 }, (_, i) => ({ value: i + 1, label: String(i + 1) }))
const WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日'].map((label, i) => ({ value: i + 1, label: `星期${label}` }))
/** 后端读回的 nth_weekday 是英文星期名（monday…），提交要数字 1–7 */
const WEEKDAY_NAMES = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
const WINDOW_PARTS = [
  { key: 'pre', label: '提前几天开始' },
  { key: 'during', label: '持续几天' },
  { key: 'post', label: '结束后还延续几天' }
]
const provenanceOptions = PROVENANCE.map(value => ({ value, label: valueLabel(value) }))

const rows = computed(() => asRows(props.modelValue))
const calendarOf = (row: Record<string, unknown>) => asRecord(row.calendar)
const calendarType = (row: Record<string, unknown>) => str(calendarOf(row).type)
const weekdayOf = (row: Record<string, unknown>) => {
  const value = calendarOf(row).weekday
  return typeof value === 'string' ? WEEKDAY_NAMES.indexOf(value) + 1 || 1 : num(value) ?? 1
}

function set(index: number, patch: Record<string, unknown>) {
  emit('update:modelValue', rows.value.map((row, i) => (i === index ? { ...row, ...patch } : row)))
}

function setCalendar(index: number, patch: Record<string, unknown>) {
  set(index, { calendar: { ...calendarOf(rows.value[index]), ...patch } })
}

function setCalendarType(index: number, type: string) {
  set(index, { calendar: { ...CALENDAR_DEFAULTS[type] } })
}

function setWindow(index: number, key: string, value: number | null | undefined) {
  set(index, { window: { ...asRecord(rows.value[index].window), [key]: typeof value === 'number' ? value : 0 } })
}

function setNote(index: number, note: string) {
  emit('update:modelValue', rows.value.map((row, i) => {
    if (i !== index) return row
    if (note.trim()) return { ...row, note }
    const { note: _removed, ...rest } = row
    return rest
  }))
}

function remove(index: number) {
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
