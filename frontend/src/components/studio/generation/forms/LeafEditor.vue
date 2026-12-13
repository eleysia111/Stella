<template>
  <!-- 文字 -->
  <StellaTextarea
    v-if="typeof modelValue === 'string' && !options"
    :model-value="modelValue"
    :autosize="{ minRows: 1, maxRows: 6 }"
    :disabled="disabled"
    :aria-label="label"
    @update:model-value="value => emit('update:modelValue', value ?? '')"
  />
  <!-- 枚举（天气、日子类型、档位、来源……） -->
  <StellaSelect
    v-else-if="typeof modelValue === 'string' && options"
    :model-value="modelValue"
    :options="options"
    :disabled="disabled"
    :aria-label="label"
    @update:model-value="value => emit('update:modelValue', value)"
  />
  <StellaInputNumber
    v-else-if="typeof modelValue === 'number'"
    :model-value="modelValue"
    :disabled="disabled"
    :aria-label="label"
    @update:model-value="value => emit('update:modelValue', typeof value === 'number' ? value : 0)"
  />
  <StellaSwitch
    v-else-if="typeof modelValue === 'boolean'"
    :model-value="modelValue"
    :label="modelValue ? '是' : '否'"
    :disabled="disabled"
    @update:model-value="value => emit('update:modelValue', value)"
  />
  <!-- 枚举列表（日子类型、天气）：多选 -->
  <StellaSelect
    v-else-if="listOptions && Array.isArray(modelValue) && modelValue.every(item => typeof item === 'string')"
    :model-value="modelValue as string[]"
    :options="listOptions"
    multiple
    :disabled="disabled"
    :aria-label="label"
    @update:model-value="value => emit('update:modelValue', value)"
  />
  <!-- 文字列表：一行一条 -->
  <LinesInput
    v-else-if="Array.isArray(modelValue) && modelValue.every(item => typeof item === 'string')"
    :model-value="modelValue as string[]"
    :min-rows="1"
    :disabled="disabled"
    :aria-label="label"
    @update:model-value="value => emit('update:modelValue', value)"
  />
  <!-- 数字列表（月份、星期、区间）：逗号分隔的数字 -->
  <StellaInput
    v-else-if="Array.isArray(modelValue) && modelValue.every(item => typeof item === 'number')"
    :model-value="(modelValue as number[]).join(', ')"
    :disabled="disabled"
    placeholder="数字，用逗号隔开"
    :aria-label="label"
    @update:model-value="value => emit('update:modelValue', numbers(String(value ?? '')))"
  />
  <!-- 对象列表：每项一张卡片，可以移除；有样子可抄时可以再加一项 -->
  <div v-else-if="Array.isArray(modelValue)" class="sf-stack">
    <RowCard v-for="(item, index) in modelValue" :key="index" :title="`${label} 第 ${index + 1} 项`" :disabled="disabled" @remove="removeAt(index)">
      <LeafEditor :model-value="item" :label="label" :disabled="disabled" @update:model-value="value => setAt(index, value)" />
    </RowCard>
    <div v-if="modelValue.length">
      <StellaButton size="sm" :disabled="disabled" @click="addLike">再加一项</StellaButton>
    </div>
  </div>
  <!-- 对象：逐个字段 -->
  <div v-else-if="modelValue && typeof modelValue === 'object'" class="sf-stack">
    <label v-for="(item, key) in modelValue as Record<string, unknown>" :key="key" class="sf-field">
      <span class="sf-label">{{ fieldLabel(String(key)) }}</span>
      <LeafEditor :model-value="item" :label="fieldLabel(String(key))" :field="String(key)" :disabled="disabled" @update:model-value="value => setKey(String(key), value)" />
    </label>
  </div>
  <span v-else class="sf-hint">（空）</span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaInput, StellaInputNumber, StellaSelect, StellaSwitch, StellaTextarea } from '@/components/ui'
import { BANDS, DAY_KINDS, PLACE_KINDS, PROVENANCE, WEATHER_KINDS } from '@/utils/generationForms'
import { fieldLabel, valueLabel } from '../labels'
import LinesInput from './LinesInput.vue'
import RowCard from './RowCard.vue'

defineOptions({ name: 'LeafEditor' })

/**
 * 兜底编辑器：给没有专门表单的结构化字段（天气事件、自定义时段、日子类型、假期、活动的高级规则……）用。
 * 按 AI 给出的结构逐层摊开，用户只改里面的文字、数字和开关，不用敲括号和引号；
 * 不能新增字段，对象列表只能照着已有的一项再加一项。结构本身以 AI 生成的为准。
 */
const props = withDefaults(defineProps<{ modelValue: unknown; label: string; field?: string; disabled?: boolean }>(), { field: '', disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

/** 已知枚举字段给选择框，避免手敲英文值 */
const ENUMS: Record<string, readonly string[]> = {
  kind: [...PLACE_KINDS, ...DAY_KINDS], day_kind: DAY_KINDS, provenance: PROVENANCE, tier_floor: BANDS, weather: WEATHER_KINDS
}
const options = computed(() => {
  const values = ENUMS[props.field]
  if (!values || typeof props.modelValue !== 'string') return null
  const list = values.includes(props.modelValue) ? values : [...values, props.modelValue]
  return list.map(value => ({ value, label: valueLabel(value) }))
})

/** 已知的枚举列表字段：选择框多选，不让用户敲英文值 */
const ENUM_LISTS: Record<string, readonly string[]> = {
  day_kinds: DAY_KINDS, exclude_day_kinds: DAY_KINDS, weather_block: WEATHER_KINDS, kinds: WEATHER_KINDS
}
const listOptions = computed(() => {
  const values = ENUM_LISTS[props.field]
  if (!values || !Array.isArray(props.modelValue)) return null
  const extra = (props.modelValue as unknown[]).filter((item): item is string => typeof item === 'string' && !values.includes(item))
  return [...values, ...extra].map(value => ({ value, label: valueLabel(value) }))
})

const numbers = (text: string) => text.split(/[,，\s]+/).map(Number).filter(n => Number.isFinite(n))

function setAt(index: number, value: unknown) {
  emit('update:modelValue', (props.modelValue as unknown[]).map((item, i) => (i === index ? value : item)))
}

function removeAt(index: number) {
  emit('update:modelValue', (props.modelValue as unknown[]).filter((_, i) => i !== index))
}

/** 照着第一项的样子加一项：文字清空，其余保留，方便直接改 */
function blank(value: unknown): unknown {
  if (typeof value === 'string') return ''
  if (Array.isArray(value)) return value.every(item => typeof item === 'string') ? [] : value.map(blank)
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, blank(v)]))
  return value
}

function addLike() {
  const list = props.modelValue as unknown[]
  emit('update:modelValue', [...list, blank(list[0])])
}

function setKey(key: string, value: unknown) {
  emit('update:modelValue', { ...(props.modelValue as Record<string, unknown>), [key]: value })
}
</script>
