<template>
  <StellaInput
    :model-value="draft"
    :prefix-icon="Search"
    :placeholder="placeholder"
    :disabled="disabled"
    :loading="loading"
    :aria-label="ariaLabel || placeholder || '搜索'"
    clearable
    @update:model-value="onInput"
    @clear="flush('')"
    @enter="flush(draft)"
  />
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { Search } from '@element-plus/icons-vue'
import StellaInput from './StellaInput.vue'

/**
 * 输入防抖后才回写 v-model；回车和清空立即生效，并额外发出 search 事件。
 * 替代各视图手写的 .filter-input。
 */
const props = withDefaults(
  defineProps<{
    modelValue?: string
    placeholder?: string
    debounce?: number
    disabled?: boolean
    loading?: boolean
    ariaLabel?: string
  }>(),
  { modelValue: '', placeholder: '搜索', debounce: 300, disabled: false, loading: false, ariaLabel: undefined }
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
  search: [value: string]
}>()

const draft = ref(props.modelValue)
let timer: ReturnType<typeof setTimeout> | undefined

watch(
  () => props.modelValue,
  value => {
    draft.value = value
  }
)

function onInput(value: string) {
  draft.value = value
  clearTimeout(timer)
  timer = setTimeout(() => emit('update:modelValue', value), props.debounce)
}

function flush(value: string) {
  clearTimeout(timer)
  draft.value = value
  emit('update:modelValue', value)
  emit('search', value)
}

onBeforeUnmount(() => clearTimeout(timer))
</script>
