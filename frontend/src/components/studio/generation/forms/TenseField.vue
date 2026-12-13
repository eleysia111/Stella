<template>
  <div class="sf-stack">
    <p class="sf-hint">
      「{{ TENSE_LABEL }}」不是一档关系，是叠在当前关系上的：两人闹别扭时，提醒加在关系提醒后面，
      每条字数和条数取当前关系和这里的较小值。
    </p>
    <div class="sf-field">
      <span class="sf-label">{{ TENSE_LABEL }}时的提醒</span>
      <StellaTextarea
        :model-value="str(record.reminder)"
        :autosize="{ minRows: 1, maxRows: 3 }"
        :maxlength="LIMITS.tenseReminder"
        show-count
        :disabled="disabled"
        :aria-label="`${TENSE_LABEL}时的提醒`"
        @update:model-value="value => set({ reminder: value ?? '' })"
      />
    </div>
    <div class="sf-field">
      <span class="sf-label">{{ TENSE_LABEL }}时的上限</span>
      <div class="sf-inline">
        <span class="sf-hint">每条最多</span>
        <StellaInputNumber
          :model-value="pair[0]"
          :min="LIMITS.limitChars[0]"
          :max="LIMITS.limitChars[1]"
          :precision="0"
          :disabled="disabled"
          :aria-label="`${TENSE_LABEL}时每条字数`"
          @update:model-value="value => setPair(0, value)"
        />
        <span class="sf-hint">字，一次最多</span>
        <StellaInputNumber
          :model-value="pair[1]"
          :min="LIMITS.limitSentences[0]"
          :max="LIMITS.limitSentences[1]"
          :precision="0"
          :disabled="disabled"
          :aria-label="`${TENSE_LABEL}时最多条数`"
          @update:model-value="value => setPair(1, value)"
        />
        <span class="sf-hint">条</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaInputNumber, StellaTextarea } from '@/components/ui'
import { asRecord, DEFAULT_TENSE_LIMITS, LIMITS, num, str, TENSE_LABEL } from '@/utils/generationForms'

/** 语气步骤的「别扭」一行（D29 §5 `tense: {reminder, limits}`）：提醒 ≤25 字，上限同关系档的取值范围 */
const props = withDefaults(defineProps<{ modelValue: unknown; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const record = computed(() => asRecord(props.modelValue))
const pair = computed((): [number | null, number | null] => {
  const value = Array.isArray(record.value.limits) ? (record.value.limits as unknown[]) : DEFAULT_TENSE_LIMITS
  return [num(value[0]), num(value[1])]
})

function set(patch: Record<string, unknown>) {
  // 两个键都写出来，顺序固定
  emit('update:modelValue', { reminder: str(record.value.reminder), limits: [...pair.value], ...patch })
}

function setPair(index: 0 | 1, value: number | null | undefined) {
  const next = [...pair.value]
  next[index] = typeof value === 'number' ? value : null
  set({ limits: next })
}
</script>
