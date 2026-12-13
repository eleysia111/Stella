<template>
  <BandFields v-if="route === 'limits'" :model-value="modelValue" mode="limits" :v2="refs.voiceV2" :disabled="disabled" @update:model-value="update" />
  <BandFields v-else-if="route === 'band_text'" :model-value="modelValue" mode="text" :v2="refs.voiceV2" :disabled="disabled" @update:model-value="update" />
  <BandFields v-else-if="route === 'band_lines'" :model-value="modelValue" mode="lines" :v2="refs.voiceV2" :disabled="disabled" @update:model-value="update" />
  <TenseField v-else-if="route === 'tense'" :model-value="modelValue" :disabled="disabled" @update:model-value="update" />
  <PairRows v-else-if="route === 'avoid_prefer'" :model-value="modelValue" :v2="refs.voiceV2" :disabled="disabled" @update:model-value="update" />
  <PlaceRows v-else-if="route === 'places'" :model-value="modelValue" :disabled="disabled" @update:model-value="update" />
  <SeasonRows v-else-if="route === 'seasons'" :model-value="modelValue" :disabled="disabled" @update:model-value="update" />
  <WeatherField v-else-if="route === 'weather'" :model-value="modelValue" :seasons="refs.seasons" :disabled="disabled" @update:model-value="update" />
  <PhysicsRows v-else-if="route === 'physics'" :model-value="modelValue" :seasons="refs.seasons" :disabled="disabled" @update:model-value="update" />
  <div v-else-if="route === 'geography'" class="sf-stack">
    <p class="sf-hint">她住的地方大概是什么样子（可空，不超过 {{ LIMITS.geography }} 字）。</p>
    <StellaTextarea
      :model-value="str(asRecord(modelValue).description)"
      :autosize="{ minRows: 2, maxRows: 8 }"
      :maxlength="LIMITS.geography"
      :disabled="disabled"
      aria-label="地理"
      @update:model-value="value => update({ ...asRecord(modelValue), description: value ?? '' })"
    />
  </div>
  <ActivityRows
    v-else-if="route === 'activities'"
    :model-value="modelValue"
    :refs="refs"
    :count="LIMITS.activities"
    hint="她日常会做的事。日程每天从这里抽，写得越具体越像真的生活。"
    :disabled="disabled"
    @update:model-value="update"
  />
  <FestivalRows v-else-if="route === 'festivals'" :model-value="modelValue" :refs="refs" :disabled="disabled" @update:model-value="update" />
  <PeriodRows v-else-if="route === 'special_periods'" :model-value="modelValue" :refs="refs" :disabled="disabled" @update:model-value="update" />
  <div v-else-if="route === 'anchor'" class="sf-stack">
    <p class="sf-hint">特殊时期按「起算日前后几天」计算时才需要，例如开学日。没有这类特殊时期就不填。</p>
    <div v-if="modelValue" class="sf-inline">
      <MonthDayField :model-value="modelValue" label="起算日" :disabled="disabled" @update:model-value="update" />
      <StellaButton variant="text" size="sm" :disabled="disabled" @click="update(null)">不需要起算日</StellaButton>
    </div>
    <div v-else>
      <StellaButton size="sm" :disabled="disabled" @click="update({ month: 9, day: 1 })">设置起算日</StellaButton>
    </div>
  </div>
  <div v-else class="sf-stack">
    <p class="sf-hint">这一项由 AI 按固定结构生成，可以直接改里面的文字和数字。</p>
    <LeafEditor :model-value="modelValue" :label="fieldLabel(field)" :field="field" :disabled="disabled" @update:model-value="update" />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaTextarea } from '@/components/ui'
import type { GenerationStepName } from '@/api/roleGeneration'
import { asRecord, LIMITS, str, type WorldRefs } from '@/utils/generationForms'
import { fieldLabel } from '../labels'
import ActivityRows from './ActivityRows.vue'
import BandFields from './BandFields.vue'
import FestivalRows from './FestivalRows.vue'
import LeafEditor from './LeafEditor.vue'
import MonthDayField from './MonthDayField.vue'
import PairRows from './PairRows.vue'
import PeriodRows from './PeriodRows.vue'
import PhysicsRows from './PhysicsRows.vue'
import PlaceRows from './PlaceRows.vue'
import SeasonRows from './SeasonRows.vue'
import TenseField from './TenseField.vue'
import WeatherField from './WeatherField.vue'
import './forms.css'

/**
 * 结构化字段 → 对应的表单。每个字段的结构来自后端 generation_schema 的校验器：
 * 能做成表单的都做成表单；没有专门表单的（天气事件、自定义时段、日子类型、假期）用兜底编辑器，
 * 按 AI 给出的结构只改文字和数字。表单发出的是结构化的值，由父组件转回草稿。
 */
const props = withDefaults(defineProps<{
  step: GenerationStepName
  field: string
  modelValue: unknown
  refs: WorldRefs
  disabled?: boolean
}>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const ROUTES: Record<string, string> = {
  'speaking_style:limits': 'limits',
  'tone:band_reminders': 'band_text',
  'tone:tone_examples': 'band_lines',
  'tone:avoid_prefer': 'avoid_prefer',
  'tone:tense': 'tense',
  'places:places': 'places',
  'places:seasons': 'seasons',
  'places:weather': 'weather',
  'places:geography': 'geography',
  'places:physics': 'physics',
  'rhythm:activities': 'activities',
  'festivals:festivals': 'festivals',
  'festivals:special_periods': 'special_periods',
  'festivals:anchor': 'anchor'
}

const route = computed(() => ROUTES[`${props.step}:${props.field}`] ?? 'leaf')

function update(value: unknown) {
  emit('update:modelValue', value)
}
</script>
