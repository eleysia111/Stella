<template>
  <StellaTextarea
    :model-value="text"
    :autosize="{ minRows, maxRows: 12 }"
    :disabled="disabled"
    :placeholder="placeholder"
    :error="error"
    :aria-label="ariaLabel"
    @update:model-value="onInput"
  />
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { StellaTextarea } from '@/components/ui'
import { lines } from '@/utils/generationForms'

/**
 * 一行一条的文字列表。输入时保留用户正在敲的原文（空行、末尾回车），只把解析后的列表往外发，
 * 外面的值变了（例如点「用这个」）且和当前原文解析结果不同，才用外面的值重写原文。
 */
const props = withDefaults(defineProps<{
  modelValue: string[]
  disabled?: boolean
  placeholder?: string
  error?: boolean
  ariaLabel?: string
  minRows?: number
}>(), { disabled: false, placeholder: '一行一条', error: false, ariaLabel: '一行一条', minRows: 2 })
const emit = defineEmits<{ 'update:modelValue': [value: string[]] }>()

const text = ref(props.modelValue.join('\n'))
watch(() => props.modelValue, value => {
  if (JSON.stringify(lines(text.value)) !== JSON.stringify(value)) text.value = value.join('\n')
})

function onInput(value: string) {
  text.value = value ?? ''
  emit('update:modelValue', lines(text.value))
}
</script>
