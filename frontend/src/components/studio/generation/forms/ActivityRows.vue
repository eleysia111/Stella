<template>
  <div class="sf-stack">
    <p class="sf-hint">
      {{ hint }}需要 {{ count[0] }}–{{ count[1] }} 条，现在 <span class="sf-count" :class="{ 'is-off': rows.length < count[0] || rows.length > count[1] }">{{ rows.length }} 条</span>。
    </p>
    <RowCard
      v-for="(row, index) in rows"
      :key="index"
      :title="str(row.material) ? brief(str(row.material)) : `第 ${index + 1} 条`"
      :disabled="disabled"
      @remove="remove(index)"
    >
      <label class="sf-field">
        <span class="sf-label">她做了什么（一句完整的话，不超过 {{ LIMITS.material }} 字）</span>
        <StellaTextarea :model-value="str(row.material)" :autosize="{ minRows: 1, maxRows: 4 }" :maxlength="LIMITS.material" placeholder="例如：在防波堤钓了一下午，钓上来一条小黑鲷" :disabled="disabled" aria-label="活动内容" @update:model-value="value => set(index, { material: value ?? '' })" />
      </label>
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">地点</span>
          <StellaSelect :model-value="str(row.place)" :options="placeOptions" :disabled="disabled" empty-text="先采纳「生活的地方」" aria-label="活动地点" @update:model-value="value => set(index, { place: value })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">可能发生的时段</span>
          <StellaSelect :model-value="strList(row.slots)" :options="slotOptions" multiple :disabled="disabled" aria-label="活动时段" @update:model-value="value => set(index, { slots: value })" />
        </label>
      </div>
      <div class="sf-grid sf-grid--3">
        <label class="sf-field">
          <span class="sf-label">持续几个时段</span>
          <StellaInputNumber :model-value="num(row.duration_slots) ?? 1" :min="1" :max="refs.slots.length" :precision="0" :disabled="disabled" aria-label="持续时段数" @update:model-value="value => set(index, { duration_slots: typeof value === 'number' ? value : 1 })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">多想跟人说（0–1）</span>
          <StellaInputNumber :model-value="num(row.share_value)" :min="0" :max="1" :step="0.1" :precision="2" :disabled="disabled" aria-label="分享价值" @update:model-value="value => set(index, { share_value: typeof value === 'number' ? value : 0 })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">多熟才会说</span>
          <StellaSelect :model-value="str(row.tier_floor)" :options="tierOptions" :disabled="disabled" aria-label="关系门槛" @update:model-value="value => set(index, { tier_floor: value })" />
        </label>
      </div>
      <div class="sf-grid sf-grid--3">
        <label class="sf-field">
          <span class="sf-label">只在这些季节（不选就是全年）</span>
          <StellaSelect :model-value="strList(row.seasons)" :options="seasonOptions" multiple :disabled="disabled" aria-label="活动季节" @update:model-value="value => setList(index, 'seasons', value)" />
        </label>
        <label class="sf-field">
          <span class="sf-label">这些天气不做（可空）</span>
          <StellaSelect :model-value="strList(row.weather_block)" :options="weatherOptions" multiple :disabled="disabled" aria-label="避开的天气" @update:model-value="value => setList(index, 'weather_block', value)" />
        </label>
        <label class="sf-field">
          <span class="sf-label">来源</span>
          <StellaSelect :model-value="str(row.provenance)" :options="provenanceOptions" :disabled="disabled" aria-label="活动来源" @update:model-value="value => set(index, { provenance: value })" />
        </label>
      </div>
      <label class="sf-field">
        <span class="sf-label">标签（一行一个，可空，最多 {{ LIMITS.activityTags }} 个）</span>
        <LinesInput :model-value="strList(row.tags)" :min-rows="1" :disabled="disabled" aria-label="活动标签" @update:model-value="value => setList(index, 'tags', value)" />
      </label>

      <template v-if="extraKeys(row).length">
        <div>
          <StellaButton variant="text" size="sm" :disabled="disabled" @click="toggle(index)">
            {{ expanded.has(index) ? '收起更多规则' : `更多规则（${extraKeys(row).length} 项，AI 生成）` }}
          </StellaButton>
        </div>
        <div v-if="expanded.has(index)" class="sf-stack">
          <p class="sf-hint">这些规则由 AI 生成，可以改里面的文字和数字，不能新增；不需要的话整条移除后重写。</p>
          <label v-for="key in extraKeys(row)" :key="key" class="sf-field">
            <span class="sf-label">{{ fieldLabel(key) }}</span>
            <LeafEditor :model-value="row[key]" :label="fieldLabel(key)" :field="key" :disabled="disabled" @update:model-value="value => set(index, { [key]: value })" />
          </label>
        </div>
      </template>
    </RowCard>
    <p v-if="!rows.length" class="sf-hint">还没有活动，点下面「添加活动」，或者让 AI 生成一份再改。</p>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= count[1]" @click="emit('update:modelValue', [...rows, newActivity()])">添加活动</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive } from 'vue'
import { StellaButton, StellaInputNumber, StellaSelect, StellaTextarea } from '@/components/ui'
import { asRows, BANDS, LIMITS, newActivity, num, PROVENANCE, str, strList, type WorldRefs } from '@/utils/generationForms'
import { fieldLabel, valueLabel } from '../labels'
import LeafEditor from './LeafEditor.vue'
import LinesInput from './LinesInput.vue'
import RowCard from './RowCard.vue'

/**
 * 活动列表（第 7 步活动库、第 8 步节日里的活动和特殊时期的活动共用）。
 * 常用字段做成表单；AI 偶尔给出的高级规则（when、followups、按季节改写……）收在「更多规则」里，
 * 用兜底编辑器改文字，提交时原样带回。地点、季节、天气、时段只能从已采纳的内容里选。
 */
const props = withDefaults(defineProps<{
  modelValue: unknown
  refs: WorldRefs
  count: readonly [number, number]
  hint?: string
  disabled?: boolean
}>(), { hint: '', disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const CORE = new Set(['material', 'place', 'slots', 'duration_slots', 'share_value', 'tier_floor', 'provenance', 'seasons', 'weather_block', 'tags'])

const rows = computed(() => asRows(props.modelValue))
const expanded = reactive(new Set<number>())

const withCurrent = (values: string[], current: string[]) => [...values, ...current.filter(value => value && !values.includes(value))]
const placeOptions = computed(() => withCurrent(props.refs.places, rows.value.map(row => str(row.place))).map(value => ({ value, label: value })))
const seasonOptions = computed(() => props.refs.seasons.map(value => ({ value, label: value })))
const weatherOptions = computed(() => props.refs.weatherKinds.map(value => ({ value, label: valueLabel(value) })))
const slotOptions = computed(() => props.refs.slots.map(slot => ({ value: slot.value, label: slot.label })))
const tierOptions = BANDS.map(value => ({ value, label: `${valueLabel(value)}就会说` }))
const provenanceOptions = PROVENANCE.map(value => ({ value, label: valueLabel(value) }))

const brief = (text: string) => (text.length > 24 ? `${text.slice(0, 24)}…` : text)
const extraKeys = (row: Record<string, unknown>) => Object.keys(row).filter(key => !CORE.has(key))

function toggle(index: number) {
  if (expanded.has(index)) expanded.delete(index)
  else expanded.add(index)
}

function set(index: number, patch: Record<string, unknown>) {
  emit('update:modelValue', rows.value.map((row, i) => (i === index ? { ...row, ...patch } : row)))
}

/** 可选的列表字段清空时去掉这个键（不写 = 全年 / 不限天气），和 AI 给的写法一致 */
function setList(index: number, key: string, value: unknown) {
  emit('update:modelValue', rows.value.map((row, i) => {
    if (i !== index) return row
    const list = Array.isArray(value) ? value : []
    if (list.length) return { ...row, [key]: list }
    const { [key]: _removed, ...rest } = row
    return rest
  }))
}

function remove(index: number) {
  expanded.clear()
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
