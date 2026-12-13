<template>
  <div class="sf-stack">
    <label class="sf-field">
      <span class="sf-label">会出现的天气</span>
      <StellaSelect :model-value="kinds" :options="kindOptions" multiple :disabled="disabled" placeholder="选天气" aria-label="会出现的天气" @update:model-value="setKinds" />
    </label>

    <div class="sf-field">
      <span class="sf-label">各季节的天气比例</span>
      <p class="sf-hint">数字越大越常见（0–100），每个季节至少有一种天气大于 0。季节来自上面的「季节」。</p>
      <p v-if="!seasons.length || !kinds.length" class="sf-hint">先在上面填好季节、选好天气，这里才能填比例。</p>
      <div v-else class="sf-table" :style="{ gridTemplateColumns: `minmax(var(--spacing-3xl), auto) repeat(${kinds.length}, minmax(calc(var(--spacing-3xl) * 2), 1fr))` }">
        <span class="sf-table__head">季节</span>
        <span v-for="kind in kinds" :key="kind" class="sf-table__head">{{ valueLabel(kind) }}</span>
        <template v-for="season in seasons" :key="season">
          <span class="sf-label">{{ season }}</span>
          <StellaInputNumber
            v-for="kind in kinds"
            :key="`${season}:${kind}`"
            :model-value="weightOf(season, kind)"
            :min="0"
            :max="100"
            :precision="0"
            :disabled="disabled"
            :aria-label="`${season}${valueLabel(kind)}的比例`"
            @update:model-value="value => setWeight(season, kind, value)"
          />
        </template>
      </div>
    </div>

    <div v-if="kinds.length" class="sf-field">
      <span class="sf-label">这种天气里不做的事（可空）</span>
      <p class="sf-hint">一行一件，每种天气最多 {{ LIMITS.weatherBlocks }} 件、每件不超过 {{ LIMITS.weatherBlock }} 字，例如「下雨：去海边」。</p>
      <div class="sf-grid">
        <label v-for="kind in kinds" :key="kind" class="sf-field">
          <span class="sf-label">{{ valueLabel(kind) }}</span>
          <LinesInput :model-value="strList(blocks[kind])" :min-rows="1" :disabled="disabled" :aria-label="`${valueLabel(kind)}天不做的事`" @update:model-value="value => setBlock(kind, value)" />
        </label>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaInputNumber, StellaSelect } from '@/components/ui'
import { asRecord, LIMITS, num, strList, WEATHER_KINDS } from '@/utils/generationForms'
import { valueLabel } from '../labels'
import LinesInput from './LinesInput.vue'

/**
 * 第 6 步「天气」：{kinds, seasonal_weights: {季节名: {天气: 比例}}, blocks?: {天气: [不做的事]}}。
 * 比例表按「季节 × 选中的天气」排成表格；季节名来自同一步的季节（seasons 由父组件传入）。
 */
const props = withDefaults(defineProps<{ modelValue: unknown; seasons: string[]; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const kindOptions = WEATHER_KINDS.map(value => ({ value, label: valueLabel(value) }))
const record = computed(() => asRecord(props.modelValue))
const kinds = computed(() => strList(record.value.kinds))
const weights = computed(() => asRecord(record.value.seasonal_weights))
const blocks = computed(() => asRecord(record.value.blocks))

const weightOf = (season: string, kind: string) => num(asRecord(weights.value[season])[kind]) ?? 0

/** 写回时只保留选中的天气和现有的季节，比例表与天气、季节始终对得上 */
function emitWith(nextKinds: string[], nextWeights: Record<string, unknown>, nextBlocks: Record<string, unknown>) {
  const seasonal = Object.fromEntries(props.seasons.map(season => {
    const table = asRecord(nextWeights[season])
    return [season, Object.fromEntries(nextKinds.map(kind => [kind, num(table[kind]) ?? 0]))]
  }))
  const kept = Object.fromEntries(Object.entries(nextBlocks).filter(([kind, items]) => nextKinds.includes(kind) && strList(items).length))
  const next: Record<string, unknown> = { ...record.value, kinds: nextKinds, seasonal_weights: seasonal }
  if (Object.keys(kept).length) next.blocks = kept
  else delete next.blocks
  emit('update:modelValue', next)
}

function setKinds(value: unknown) {
  // 按固定顺序排，选择先后不影响内容
  const picked = Array.isArray(value) ? WEATHER_KINDS.filter(kind => value.includes(kind)) : []
  emitWith([...picked], weights.value, blocks.value)
}

function setWeight(season: string, kind: string, value: number | null | undefined) {
  const table = { ...asRecord(weights.value[season]), [kind]: typeof value === 'number' ? value : 0 }
  emitWith(kinds.value, { ...weights.value, [season]: table }, blocks.value)
}

function setBlock(kind: string, value: string[]) {
  emitWith(kinds.value, weights.value, { ...blocks.value, [kind]: value })
}
</script>
