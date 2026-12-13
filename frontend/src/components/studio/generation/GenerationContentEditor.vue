<template>
  <div class="generation-editor">
    <div v-for="field in fields" :key="field.key" class="generation-editor__field" :class="{ 'is-structured': field.kind === 'json' }">
      <span class="generation-editor__label">
        {{ fieldLabel(field.key) }}
        <span v-if="field.kind === 'list'" class="generation-editor__hint">一行一条</span>
      </span>

      <!-- 结构化字段：表单，不让用户敲括号和引号 -->
      <template v-if="field.kind === 'json'">
        <StructuredField
          v-if="parsed[field.key].ok"
          :step="step"
          :field="field.key"
          :model-value="parsed[field.key].value"
          :refs="refs"
          :disabled="disabled"
          @update:model-value="value => updateStructured(field.key, value)"
        />
        <!-- 旧版本手写坏了的内容：原文保留给用户看，可以清空后用表单重填 -->
        <div v-else class="generation-editor__broken">
          <StellaAlert type="warning" title="这一项是以前手写的，格式读不出来" description="原文留在下面供参考。清空后会换成表单重新填写，或者让 AI 重新生成。" />
          <StellaTextarea :model-value="modelValue[field.key] ?? ''" readonly :autosize="{ minRows: 2, maxRows: 8 }" :aria-label="`${fieldLabel(field.key)}原文`" />
          <div>
            <StellaButton size="sm" :disabled="disabled" @click="update(field.key, '')">清空，改用表单</StellaButton>
          </div>
        </div>
      </template>

      <StellaTextarea
        v-else
        :model-value="modelValue[field.key] ?? ''"
        :autosize="{ minRows: field.kind === 'text' ? 2 : 3, maxRows: 16 }"
        :disabled="disabled"
        :error="Boolean(errors[field.key])"
        :aria-label="fieldLabel(field.key)"
        @update:model-value="value => update(field.key, value)"
      />
      <p v-if="errors[field.key]" class="generation-editor__error" role="alert">{{ errors[field.key] }}</p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaAlert, StellaButton, StellaTextarea } from '@/components/ui'
import type { GenerationStepName } from '@/api/roleGeneration'
import type { DraftField, Drafts } from '@/utils/generationDraft'
import { renameSeasonWeights, type WorldRefs } from '@/utils/generationForms'
import StructuredField from './forms/StructuredField.vue'
import { fieldLabel } from './labels'

/**
 * 工坊一步的编辑区（v1.1.1 G8；v1.1.2 起结构化字段改成表单）。文字 → 文本框，文字列表 → 一行一条，
 * 结构化字段（上限、语气范例、地点、季节、天气、活动、节日……）→ 表单。
 * 草稿仍以文本存在父组件（v-model），结构化字段是 JSON 文本：表单只是它的编辑方式，
 * 「改没改过」「是不是空的」「AI 生成带草稿」的逻辑都不变。校验以服务端为准，前端只做前置提示。
 */
const props = withDefaults(defineProps<{
  step: GenerationStepName
  fields: DraftField[]
  modelValue: Drafts
  refs: WorldRefs
  errors?: Record<string, string>
  disabled?: boolean
}>(), { errors: () => ({}), disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: Drafts] }>()

/** 结构化字段的当前值；空着是 undefined（表单按空白显示），读不出来的旧手写内容 ok=false */
const parsed = computed(() => Object.fromEntries(props.fields.filter(field => field.kind === 'json').map(field => {
  const raw = props.modelValue[field.key] ?? ''
  if (!raw.trim()) return [field.key, { ok: true, value: undefined }]
  try {
    return [field.key, { ok: true, value: JSON.parse(raw) as unknown }]
  } catch {
    return [field.key, { ok: false, value: undefined }]
  }
})) as Record<string, { ok: boolean; value: unknown }>)

const serialize = (value: unknown) => (value === null || value === undefined ? '' : JSON.stringify(value, null, 2))

function update(key: string, value: string) {
  emit('update:modelValue', { ...props.modelValue, [key]: value ?? '' })
}

function updateStructured(key: string, value: unknown) {
  const next: Drafts = { ...props.modelValue, [key]: serialize(value) }
  // 第 6 步改季节名时，天气比例跟着改名，免得比例表挂在旧名字上
  if (props.step === 'places' && key === 'seasons' && parsed.value.weather?.ok && parsed.value.weather.value) {
    next.weather = serialize(renameSeasonWeights(parsed.value.weather.value, parsed.value.seasons?.value, value))
  }
  emit('update:modelValue', next)
}
</script>

<style scoped>
.generation-editor {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.generation-editor__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.generation-editor__field.is-structured {
  gap: var(--spacing-sm);
}

.generation-editor__label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.generation-editor__field.is-structured > .generation-editor__label {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.generation-editor__hint {
  margin-left: var(--spacing-sm);
  color: var(--color-text-tertiary);
}

.generation-editor__broken {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.generation-editor__error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}
</style>
