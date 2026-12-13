<template>
  <aside class="provider-list" aria-label="供应商列表">
    <div class="provider-list__body">
      <StellaSkeleton v-if="loading && !items.length" :rows="4" />

      <!-- 错误详情和重试在右栏（更宽），这里只标明状态 -->
      <StellaEmpty v-else-if="error && !items.length" size="sm" title="列表读取失败" />

      <!-- 完整说明和主操作在右栏，这里只占位 -->
      <StellaEmpty v-else-if="!items.length" size="sm" title="列表是空的" />

      <!-- N12 §2：按类型分组，对话和生图各有一个「使用中」 -->
      <template v-else>
      <section v-for="group in groups" :key="group.kind" class="provider-list__group" :aria-label="`${group.label}供应商`">
      <h3 class="provider-list__group-title">{{ group.label }}</h3>
      <ul class="provider-list__items" role="listbox" :aria-label="`${group.label}供应商`" :aria-activedescendant="group.items.some(item => item.id === selectedId) ? `provider-${selectedId}` : undefined">
        <li
          v-for="item in group.items"
          :id="`provider-${item.id}`"
          :key="item.id"
          class="provider-list__item"
          :class="{ 'is-selected': item.id === selectedId, 'is-disabled': !item.enabled }"
          role="option"
          :aria-selected="item.id === selectedId"
          tabindex="0"
          @click="emit('select', item.id)"
          @keydown.enter.prevent="emit('select', item.id)"
          @keydown.space.prevent="emit('select', item.id)"
        >
          <div class="provider-list__row">
            <span class="provider-list__name">{{ item.name }}</span>
            <StellaBadge v-if="item.active" status="success" :text="`${PROVIDER_KIND_LABELS[providerKindOf(item)]} · 使用中`" />
            <StellaBadge v-else-if="!item.enabled" text="已停用" />
          </div>
          <StellaStatusLight v-bind="lightOf(item)" />
          <span class="provider-list__model">{{ item.selected_model || '未选择模型' }}</span>
        </li>
      </ul>
      </section>
      </template>
    </div>

    <div class="provider-list__footer">
      <StellaButton :icon="Plus" :disabled="adding" @click="emit('add')">添加供应商</StellaButton>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { Plus } from '@element-plus/icons-vue'
import {
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaSkeleton,
  StellaStatusLight
} from '@/components/ui'
import { providerKindOf, type ProviderConfig, type ProviderKind } from '@/api/settings'
import type { RequestFailure } from '@/api/response'
import { PROVIDER_KIND_LABELS, lastTestSummary, providerStatusTest } from '@/utils/providers'

/** 左栏：名称 + 最近一次测试的状态灯 + 模型名；使用中的那个带「使用中」（规划 §5.9） */
const props = defineProps<{
  items: ProviderConfig[]
  selectedId: string | null
  loading: boolean
  error: RequestFailure | null
  /** 正在填写新供应商时禁用「添加」，避免重复打开 */
  adding: boolean
}>()

const emit = defineEmits<{ select: [id: string]; add: [] }>()

/** 只列有供应商的那一类；没有生图供应商时就只有「对话」一组 */
const groups = computed(() => (['chat', 'image'] as ProviderKind[])
  .map(kind => ({ kind, label: PROVIDER_KIND_LABELS[kind], items: props.items.filter(item => providerKindOf(item) === kind) }))
  .filter(group => group.items.length))

function lightOf(item: ProviderConfig) {
  // G11：优先生成测试，没有时显示连接测试
  const summary = lastTestSummary(providerStatusTest(item))
  // 列表里只放一行：失败原因放 detail 会挤掉模型名，留给右栏
  return { status: summary.status, label: summary.label }
}
</script>

<style scoped>
.provider-list__group + .provider-list__group {
  margin-top: var(--spacing-md);
}

.provider-list__group-title {
  margin: 0 0 var(--spacing-xs);
  padding: 0 var(--spacing-sm);
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-tertiary);
}

.provider-list {
  display: flex;
  flex-direction: column;
  width: 280px;
  flex-shrink: 0;
  min-height: 0;
  border-right: 1px solid var(--color-border-light);
}

.provider-list__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: var(--spacing-md);
}

.provider-list__items {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.provider-list__item {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding: var(--spacing-md);
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: background-color var(--transition-fast) ease-out, border-color var(--transition-fast) ease-out;
}

.provider-list__item:hover {
  background-color: var(--color-bg-hover);
}

.provider-list__item:focus-visible {
  outline: none;
  border-color: var(--color-primary-cyan);
}

/* 选中项：青色线条 + 文字（积木裁决：青 = 线条），不做填充块 */
.provider-list__item.is-selected {
  border-color: var(--color-primary-cyan);
  background-color: var(--color-bg-tertiary);
}

.provider-list__item.is-selected .provider-list__name {
  color: var(--color-primary-cyan);
}

.provider-list__item.is-disabled .provider-list__name {
  color: var(--color-text-tertiary);
}

.provider-list__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.provider-list__name {
  overflow: hidden;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.provider-list__model {
  overflow: hidden;
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.provider-list__footer {
  padding: var(--spacing-md);
  border-top: 1px solid var(--color-border-light);
}
</style>
