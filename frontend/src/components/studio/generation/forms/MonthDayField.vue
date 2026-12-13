<template>
  <div class="sf-inline">
    <StellaSelect :model-value="month" :options="MONTHS" :disabled="disabled" :aria-label="`${label}的月`" @update:model-value="value => emitWith(Number(value), day)" />
    <StellaSelect :model-value="day" :options="DAYS" :disabled="disabled" :aria-label="`${label}的日`" @update:model-value="value => emitWith(month, Number(value))" />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaSelect } from '@/components/ui'
import { asRecord, num } from '@/utils/generationForms'

/** {month, day}：两个选择框，不用手敲日期 */
const props = withDefaults(defineProps<{ modelValue: unknown; label: string; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: { month: number; day: number }] }>()

const MONTHS = Array.from({ length: 12 }, (_, i) => ({ value: i + 1, label: `${i + 1} 月` }))
const DAYS = Array.from({ length: 31 }, (_, i) => ({ value: i + 1, label: `${i + 1} 日` }))

const month = computed(() => num(asRecord(props.modelValue).month) ?? 1)
const day = computed(() => num(asRecord(props.modelValue).day) ?? 1)

function emitWith(m: number, d: number) {
  emit('update:modelValue', { month: m, day: d })
}
</script>
