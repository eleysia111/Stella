<template>
  <div class="sf-stack">
    <p class="sf-hint">
      她平时会去的地方，{{ LIMITS.places[0] }}–{{ LIMITS.places[1] }} 个，名称不能重复。后面的活动、身边的人会按名称引用这里的地点。
    </p>
    <RowCard
      v-for="(row, index) in rows"
      :key="index"
      :title="str(row.name) || `第 ${index + 1} 个地点`"
      :disabled="disabled"
      @remove="remove(index)"
    >
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">名称</span>
          <StellaInput :model-value="str(row.name)" :maxlength="LIMITS.placeName" placeholder="例如：防波堤" :disabled="disabled" aria-label="地点名称" @update:model-value="value => set(index, { name: String(value ?? '') })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">类型</span>
          <StellaSelect :model-value="str(row.kind)" :options="kindOptions" :disabled="disabled" aria-label="地点类型" @update:model-value="value => set(index, { kind: value })" />
        </label>
      </div>
      <label class="sf-field">
        <span class="sf-label">描述（可空，不超过 {{ LIMITS.placeDescription }} 字）</span>
        <StellaTextarea :model-value="str(row.description)" :autosize="{ minRows: 1, maxRows: 4 }" :maxlength="LIMITS.placeDescription" :disabled="disabled" aria-label="地点描述" @update:model-value="value => set(index, { description: value ?? '' })" />
      </label>
      <div class="sf-grid">
        <label class="sf-field">
          <span class="sf-label">标签（一行一个，最多 {{ LIMITS.placeTags }} 个）</span>
          <LinesInput :model-value="strList(row.tags)" :min-rows="1" :disabled="disabled" aria-label="地点标签" @update:model-value="value => set(index, { tags: value })" />
        </label>
        <label class="sf-field">
          <span class="sf-label">来源</span>
          <StellaSelect :model-value="str(row.provenance)" :options="provenanceOptions" :disabled="disabled" aria-label="地点来源" @update:model-value="value => set(index, { provenance: value })" />
        </label>
      </div>
    </RowCard>
    <p v-if="!rows.length" class="sf-hint">还没有地点，至少要有一个。</p>
    <div>
      <StellaButton size="sm" :disabled="disabled || rows.length >= LIMITS.places[1]" @click="emit('update:modelValue', [...rows, newPlace()])">添加地点</StellaButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaButton, StellaInput, StellaSelect, StellaTextarea } from '@/components/ui'
import { asRows, LIMITS, newPlace, PLACE_KINDS, PROVENANCE, str, strList } from '@/utils/generationForms'
import { valueLabel } from '../labels'
import LinesInput from './LinesInput.vue'
import RowCard from './RowCard.vue'

/** 第 6 步「地点」：每个地点一张卡片，类型和来源用选择框 */
const props = withDefaults(defineProps<{ modelValue: unknown; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const rows = computed(() => asRows(props.modelValue))
const kindOptions = PLACE_KINDS.map(value => ({ value, label: valueLabel(value) }))
const provenanceOptions = PROVENANCE.map(value => ({ value, label: valueLabel(value) }))

function set(index: number, patch: Record<string, unknown>) {
  emit('update:modelValue', rows.value.map((row, i) => (i === index ? { ...row, ...patch } : row)))
}

function remove(index: number) {
  emit('update:modelValue', rows.value.filter((_, i) => i !== index))
}
</script>
