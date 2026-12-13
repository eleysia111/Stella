<template>
  <div class="sf-stack">
    <p class="sf-hint">
      左边写她不该说的话，右边写换成她会怎么说。需要 {{ range[0] }}–{{ range[1] }} 组，每格不超过 {{ LIMITS.avoidPreferText }} 字。
      <span class="sf-count" :class="{ 'is-off': !countOk }">现在 {{ rows.length }} 组</span>
    </p>
    <div v-for="(row, index) in rows" :key="index" class="sf-pair">
      <StellaInput
        :model-value="str(row.avoid)"
        :maxlength="LIMITS.avoidPreferText"
        placeholder="不要这样说"
        :disabled="disabled"
        :aria-label="`第 ${index + 1} 组：不要这样说`"
        @update:model-value="value => set(index, 'avoid', value)"
      />
      <span class="sf-arrow" aria-hidden="true">→</span>
      <StellaInput
        :model-value="str(row.prefer)"
        :maxlength="LIMITS.avoidPreferText"
        placeholder="要这样说"
        :disabled="disabled"
        :aria-label="`第 ${index + 1} 组：要这样说`"
        @update:model-value="value => set(index, 'prefer', value)"
      />
      <StellaButton variant="text" size="sm" :disabled="disabled" :aria-label="`移除第 ${index + 1} 组`" @click="remove(index)">移除</StellaButton>
    </div>
    <p v-if="!rows.length" class="sf-hint">还没有写，点下面「添加一组」。</p>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= range[1]" @click="add">添加一组</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaInput } from '@/components/ui'
import { asRows, LIMITS, str } from '@/utils/generationForms'

/** 第 5 步「不要这样说 → 要这样说」（avoid_prefer）：一行两格，可增删 */
/** v2：第 2 版说话方式（D29）要 3–20 组，第 1 版 5–12 组 */
const props = withDefaults(defineProps<{ modelValue: unknown; v2?: boolean; disabled?: boolean }>(), { v2: false, disabled: false })
const range = computed(() => (props.v2 ? LIMITS.avoidPreferV2 : LIMITS.avoidPrefer))
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const rows = computed(() => asRows(props.modelValue))
const countOk = computed(() => rows.value.length >= range.value[0] && rows.value.length <= range.value[1])

function set(index: number, key: 'avoid' | 'prefer', value: string | number | null | undefined) {
  emit('update:modelValue', rows.value.map((row, i) => (i === index ? { ...row, [key]: String(value ?? '') } : row)))
}

function add() {
  emit('update:modelValue', [...rows.value, { avoid: '', prefer: '' }])
}

function remove(index: number) {
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
