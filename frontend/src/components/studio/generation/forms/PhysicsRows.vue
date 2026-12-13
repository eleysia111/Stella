<template>
  <div class="sf-stack">
    <p class="sf-hint">这个世界里一定成立的事，例如「冬天海边很冷，不会下海游泳」。最多 {{ LIMITS.physics }} 条，可以不写。</p>
    <RowCard v-for="(row, index) in rows" :key="index" :title="`第 ${index + 1} 条`" :disabled="disabled" @remove="remove(index)">
      <label class="sf-field">
        <span class="sf-label">事实（不超过 {{ LIMITS.physicsFact }} 字）</span>
        <StellaTextarea :model-value="str(row.fact)" :autosize="{ minRows: 1, maxRows: 4 }" :maxlength="LIMITS.physicsFact" :disabled="disabled" aria-label="物理约束" @update:model-value="value => set(index, { fact: value ?? '' })" />
      </label>
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">只在这些季节成立（不选就是全年）</span>
          <StellaSelect :model-value="strList(row.seasons)" :options="seasonOptions" multiple :disabled="disabled" :empty-text="'先在上面填季节'" aria-label="成立的季节" @update:model-value="value => set(index, { seasons: value })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">因此不会出现的词（一行一个，可空）</span>
          <LinesInput :model-value="strList(row.forbid)" :min-rows="1" :disabled="disabled" aria-label="不会出现的词" @update:model-value="value => set(index, { forbid: value })" />
        </label>
      </div>
    </RowCard>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= LIMITS.physics" @click="emit('update:modelValue', [...rows, newPhysics()])">添加一条</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaSelect, StellaTextarea } from '@/components/ui'
import { asRecord, LIMITS, newPhysics, str, strList } from '@/utils/generationForms'
import LinesInput from './LinesInput.vue'
import RowCard from './RowCard.vue'

/**
 * 第 6 步「物理约束」：[{fact, seasons?, forbid?}]。
 * 旧模板把它当成一行一条的文字，提交会被后端拒绝（要的是对象）；这里按对象编辑，
 * 读到旧的纯文字也转成 {fact}，不丢内容。
 */
const props = withDefaults(defineProps<{ modelValue: unknown; seasons: string[]; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const rows = computed(() => (Array.isArray(props.modelValue) ? props.modelValue : []).map(row => (typeof row === 'string' ? { fact: row } : asRecord(row))))
const seasonOptions = computed(() => props.seasons.map(value => ({ value, label: value })))

function set(index: number, patch: Record<string, unknown>) {
  emit('update:modelValue', rows.value.map((row, i) => (i === index ? { ...row, ...patch } : row)))
}

function remove(index: number) {
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
