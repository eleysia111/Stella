<template>
  <div class="sf-stack">
    <p class="sf-hint">{{ hint }}</p>
    <div v-for="band in bands" :key="band" class="sf-field">
      <span class="sf-label">
        {{ BAND_LABELS[band] }}
        <span v-if="mode === 'lines'" class="sf-count" :class="{ 'is-off': !countOk(band) }">
          · {{ listOf(band).length }} 条（{{ rule.examples[0] }}–{{ rule.examples[1] }} 条）
        </span>
      </span>

      <StellaTextarea
        v-if="mode === 'text'"
        :model-value="textOf(band)"
        :autosize="{ minRows: 2, maxRows: 6 }"
        :maxlength="rule.reminder"
        show-count
        :disabled="disabled"
        :aria-label="`${BAND_LABELS[band]}的提醒`"
        @update:model-value="value => set(band, value ?? '')"
      />

      <LinesInput
        v-else-if="mode === 'lines'"
        :model-value="listOf(band)"
        :min-rows="3"
        :disabled="disabled"
        :placeholder="`一行一句，${BAND_LABELS[band]}时她会怎么说`"
        :aria-label="`${BAND_LABELS[band]}的语气范例`"
        @update:model-value="value => set(band, value)"
      />

      <div v-else class="sf-inline">
        <span class="sf-hint">每条最多</span>
        <StellaInputNumber
          :model-value="pairOf(band)[0]"
          :min="LIMITS.limitChars[0]"
          :max="LIMITS.limitChars[1]"
          :precision="0"
          :disabled="disabled"
          :aria-label="`${BAND_LABELS[band]}每条字数`"
          @update:model-value="value => setPair(band, 0, value)"
        />
        <span class="sf-hint">字，一次最多</span>
        <StellaInputNumber
          :model-value="pairOf(band)[1]"
          :min="LIMITS.limitSentences[0]"
          :max="LIMITS.limitSentences[1]"
          :precision="0"
          :disabled="disabled"
          :aria-label="`${BAND_LABELS[band]}最多条数`"
          @update:model-value="value => setPair(band, 1, value)"
        />
        <span class="sf-hint">条</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaInputNumber, StellaTextarea } from '@/components/ui'
import { asRecord, BAND_LABELS, bandsOf, LIMITS, num, str, strList, VOICE_BANDS_V2, type Band } from '@/utils/generationForms'
import LinesInput from './LinesInput.vue'

/**
 * 按关系档位分的字段。第 1 版三档（陌生 / 熟人 / 亲近），第 2 版五档（加动心 / 恋人，D29）；
 * 档数看内容本身，空的时候看会话版本（v2），已写成三档的不改形状。
 * - text：每档一句提醒（band_reminders，必填；第 1 版 ≤200 字，第 2 版 ≤25 字）
 * - lines：每档范例，一行一句（tone_examples；第 1 版 3–6 句、每句 ≤120 字，第 2 版 4–6 句、每句 ≤25 字）
 * - limits：每档两个数字「每条字数 / 最多条数」（speaking_style.limits）
 */
const props = withDefaults(defineProps<{ modelValue: unknown; mode: 'text' | 'lines' | 'limits'; v2?: boolean; disabled?: boolean }>(), {
  v2: false,
  disabled: false
})
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const record = computed(() => asRecord(props.modelValue))
const bands = computed(() => bandsOf(props.modelValue, props.v2))
const rule = computed(() => bands.value === VOICE_BANDS_V2
  ? { reminder: LIMITS.bandReminderV2, examples: LIMITS.toneExamplesV2, example: LIMITS.toneExampleV2 }
  : { reminder: LIMITS.bandReminder, examples: LIMITS.toneExamples, example: LIMITS.toneExample })

const hint = computed(() => ({
  text: `每档一句短提醒，告诉她在这个关系下怎么说话；每档必填，不超过 ${rule.value.reminder} 字。`,
  lines: bands.value === VOICE_BANDS_V2
    ? `每档写 ${rule.value.examples[0]}–${rule.value.examples[1]} 句她会说的原话，一行一句，每句不超过 ${rule.value.example} 字；至少一半不带「!」「~」，各档不要写同一句。`
    : `每档写 ${rule.value.examples[0]}–${rule.value.examples[1]} 句她会说的原话，一行一句，每句不超过 ${rule.value.example} 字。`,
  limits: `每条消息的字数上限（${LIMITS.limitChars[0]}–${LIMITS.limitChars[1]}）和一次最多发几条（${LIMITS.limitSentences[0]}–${LIMITS.limitSentences[1]}）。这是天花板，不是目标。`
})[props.mode])

const textOf = (band: Band) => str(record.value[band])
const listOf = (band: Band) => strList(record.value[band])
const pairOf = (band: Band): [number | null, number | null] => {
  const pair = Array.isArray(record.value[band]) ? (record.value[band] as unknown[]) : []
  return [num(pair[0]), num(pair[1])]
}
const countOk = (band: Band) => {
  const n = listOf(band).length
  return n >= rule.value.examples[0] && n <= rule.value.examples[1]
}

function set(band: Band, value: unknown) {
  // 每档都写出来，键的顺序固定，避免「没改却显示改过」
  const next = Object.fromEntries(bands.value.map(item => [item, item === band ? value : record.value[item] ?? (props.mode === 'text' ? '' : [])]))
  emit('update:modelValue', { ...record.value, ...next })
}

function setPair(band: Band, index: 0 | 1, value: number | null | undefined) {
  const pair = [...pairOf(band)]
  pair[index] = typeof value === 'number' ? value : null
  set(band, pair)
}
</script>
