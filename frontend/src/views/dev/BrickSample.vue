<template>
  <span v-if="!applicable" class="brick-sample__na">不适用</span>

  <template v-else-if="brick === 'StellaButton'">
    <StellaButton
      v-if="state === 'empty'"
      variant="text"
    >文字按钮</StellaButton>
    <div v-else class="brick-sample__stack">
      <StellaButton variant="primary" :disabled="isDisabled" :loading="isLoading">主操作</StellaButton>
      <StellaButton :disabled="isDisabled" :loading="isLoading">次操作</StellaButton>
      <StellaButton v-if="state === 'error'" variant="danger">删除</StellaButton>
      <StellaButton v-else variant="ghost" :disabled="isDisabled">幽灵</StellaButton>
    </div>
  </template>

  <StellaIconButton
    v-else-if="brick === 'StellaIconButton'"
    :icon="Delete"
    label="删除"
    :variant="state === 'focus' ? 'secondary' : 'ghost'"
    :disabled="isDisabled"
    :loading="isLoading"
  />

  <StellaInput
    v-else-if="brick === 'StellaInput'"
    v-model="text"
    placeholder="角色名称"
    aria-label="角色名称"
    clearable
    :disabled="isDisabled"
    :loading="isLoading"
    :error="state === 'error' ? '名称不能为空' : undefined"
  />

  <StellaTextarea
    v-else-if="brick === 'StellaTextarea'"
    v-model="text"
    placeholder="人设描述"
    aria-label="人设描述"
    :rows="2"
    :maxlength="120"
    show-count
    :disabled="isDisabled"
    :loading="isLoading"
    :error="state === 'error' ? '超过长度上限' : undefined"
  />

  <StellaSearchInput
    v-else-if="brick === 'StellaSearchInput'"
    v-model="text"
    placeholder="搜索联系人"
    :disabled="isDisabled"
    :loading="isLoading"
  />

  <StellaSelect
    v-else-if="brick === 'StellaSelect'"
    v-model="choice"
    :options="state === 'empty' ? [] : OPTIONS"
    aria-label="排序方式"
    :disabled="isDisabled"
    :loading="isLoading"
    :error="state === 'error' ? '请选择排序方式' : undefined"
  />

  <StellaDatePicker
    v-else-if="brick === 'StellaDatePicker'"
    v-model="date"
    aria-label="开始日期"
    :disabled="isDisabled"
    :loading="isLoading"
    :error="state === 'error' ? '开始日期晚于结束日期' : undefined"
  />

  <StellaInputNumber
    v-else-if="brick === 'StellaInputNumber'"
    v-model="num"
    :min="0"
    :max="10"
    aria-label="重要度"
    :disabled="isDisabled"
    :loading="isLoading"
    :error="state === 'error' ? '超出范围' : undefined"
  />

  <StellaGlassCard
    v-else-if="brick === 'StellaGlassCard'"
    padding="sm"
    :hoverable="state === 'hover'"
    :glow="state === 'focus' ? 'cyan' : 'none'"
    title="卡片"
  >
    <span class="brick-sample__text">{{ state === 'hover' ? 'hoverable' : state === 'focus' ? 'glow=cyan' : '内容区' }}</span>
  </StellaGlassCard>

  <div v-else-if="brick === 'StellaBadge'" class="brick-sample__stack">
    <StellaBadge v-if="state === 'error'" status="error" text="失败" />
    <template v-else>
      <StellaBadge layer="episodic" text="情节" />
      <StellaBadge text="草稿" />
    </template>
  </div>

  <StellaEmpty
    v-else-if="brick === 'StellaEmpty'"
    size="sm"
    title="暂无记录"
    description="调整筛选后再试"
  />
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { Delete } from '@element-plus/icons-vue'
import {
  StellaBadge,
  StellaButton,
  StellaDatePicker,
  StellaEmpty,
  StellaGlassCard,
  StellaIconButton,
  StellaInput,
  StellaInputNumber,
  StellaSearchInput,
  StellaSelect,
  StellaTextarea
} from '@/components/ui'
import type { BrickName, BrickState } from './bricksCatalog'

const props = defineProps<{ brick: BrickName; state: BrickState }>()

/** 某一态对积木无意义时显示「不适用」（积木规范 §4 开头） */
const NOT_APPLICABLE: Partial<Record<BrickName, BrickState[]>> = {
  StellaButton: [],
  StellaIconButton: ['error', 'empty'],
  StellaInput: ['empty'],
  StellaTextarea: ['empty'],
  StellaSearchInput: ['error', 'empty'],
  StellaDatePicker: ['empty'],
  StellaInputNumber: ['empty'],
  StellaGlassCard: ['disabled', 'loading', 'error', 'empty'],
  StellaBadge: ['hover', 'focus', 'disabled', 'loading', 'empty'],
  StellaEmpty: ['default', 'hover', 'focus', 'disabled', 'loading', 'error']
}

const applicable = computed(() => !(NOT_APPLICABLE[props.brick] ?? []).includes(props.state))
const isDisabled = computed(() => props.state === 'disabled')
const isLoading = computed(() => props.state === 'loading')

const OPTIONS = [
  { label: '名称 A-Z', value: 'name_asc' },
  { label: '名称 Z-A', value: 'name_desc' },
  { label: '最近更新', value: 'updated', disabled: true }
]

const text = ref('')
const choice = ref<string | number | boolean | (string | number | boolean)[] | null | undefined>('name_asc')
const date = ref<string | [string, string] | null | undefined>(undefined)
const num = ref<number | null>(3)
</script>

<style scoped>
.brick-sample__na {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.brick-sample__stack {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
}

.brick-sample__text {
  color: var(--color-text-secondary);
  font-size: var(--font-size-small);
}
</style>
