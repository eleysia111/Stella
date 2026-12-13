<template>
  <div class="picker">
    <StellaTabs v-model="kind" :tabs="kindTabs" />
    <div class="picker__bar">
      <StellaSearchInput
        v-model="query"
        class="picker__search"
        placeholder="搜索备注名"
        aria-label="搜索会话"
        :disabled="loading || Boolean(error) || items.length === 0"
      />
    </div>

    <StellaSkeleton v-if="loading" :rows="4" />
    <StellaInlineError v-else-if="error" :error="error" :retry="() => emit('reload')" />
    <StellaEmpty
      v-else-if="items.length === 0"
      size="sm"
      title="这个微信里还没有会话"
      description="先在微信里和对方聊一句，再回来点「重新读取」。"
    />
    <StellaEmpty v-else-if="visible.length === 0" size="sm" title="没有匹配的会话" :description="emptyHint" />
    <ul v-else class="picker__list" :aria-label="kind === 'group' ? '群聊' : '联系人'">
      <li v-for="item in visible" :key="item.conversation_ref" class="picker__row" :class="{ 'is-checked': modelValue.includes(item.conversation_ref) }">
        <StellaCheckbox
          :model-value="modelValue.includes(item.conversation_ref)"
          :disabled="disabled"
          @update:model-value="value => toggle(item.conversation_ref, value === true)"
        >
          <span class="picker__item">
            <StellaAvatar :name="item.label" :size="32" />
            <span class="picker__text">
              <span class="picker__name">{{ item.label }}</span>
              <span class="picker__meta">{{ metaOf(item) }}</span>
            </span>
          </span>
        </StellaCheckbox>
      </li>
    </ul>
    <p v-if="!loading && !error && items.length" class="picker__summary" aria-live="polite">
      已选 {{ counts.private }} 个联系人、{{ counts.group }} 个群
    </p>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  StellaAvatar,
  StellaCheckbox,
  StellaEmpty,
  StellaInlineError,
  StellaSearchInput,
  StellaSkeleton,
  StellaTabs,
  type StellaTab
} from '@/components/ui'
import type { ConversationCandidate, ConversationKind } from '@/api/wechatChannel'
import { formatProjectDateTime } from '@/utils/time'
import { NO_ACTIVITY, conversationNote } from './labels'

/**
 * 白名单选择（N8 §5 allowlist）。没勾的会话 Stella 不读也不回；群里只在被 @ 或叫到名字时回复（§12 决定 1）。
 * 只展示 discovery 给出的脱敏标识与显示名，不出现 wxid。
 */
const props = withDefaults(defineProps<{
  items: ConversationCandidate[]
  modelValue: string[]
  loading?: boolean
  error?: unknown
  disabled?: boolean
}>(), { loading: false, disabled: false })

const emit = defineEmits<{ 'update:modelValue': [value: string[]]; reload: [] }>()

const kind = ref<ConversationKind>('private')
const query = ref('')

const counts = computed(() => {
  const chosen = new Set(props.modelValue)
  const picked = props.items.filter(item => chosen.has(item.conversation_ref))
  return { private: picked.filter(item => item.kind === 'private').length, group: picked.filter(item => item.kind === 'group').length }
})
const total = (value: ConversationKind) => props.items.filter(item => item.kind === value).length
const kindTabs = computed<StellaTab[]>(() => [
  { label: '联系人', name: 'private', badge: total('private'), disabled: props.loading || Boolean(props.error) },
  { label: '群聊', name: 'group', badge: total('group'), disabled: props.loading || Boolean(props.error) }
])

const visible = computed(() => {
  const text = query.value.trim()
  return props.items.filter(item => item.kind === kind.value && (!text || item.label.includes(text)))
})
const emptyHint = computed(() => (query.value.trim() ? '换个关键词试试。' : kind.value === 'group' ? '这个微信里没有群聊。' : '这个微信里没有联系人。'))

function metaOf(item: ConversationCandidate) {
  const note = conversationNote(item.label)
  if (note) return note
  if (!item.last_active_at) return NO_ACTIVITY
  const when = formatProjectDateTime(new Date(item.last_active_at), { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
  return `${item.kind === 'group' ? '最近活跃' : '最近聊天'} ${when}${item.kind === 'group' ? ' · 只在被 @ 或叫到名字时回复' : ''}`
}

function toggle(conversationRef: string, checked: boolean) {
  const next = props.modelValue.filter(item => item !== conversationRef)
  if (checked) next.push(conversationRef)
  emit('update:modelValue', next)
}
</script>

<style scoped>
.picker {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.picker__bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-md);
}

.picker__search {
  flex: 1;
  min-width: 180px;
}

.picker__list {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
  max-height: 320px;
  overflow-y: auto;
}

.picker__row {
  padding: var(--spacing-sm) var(--spacing-md);
  transition: background var(--transition-normal) var(--easing-ease-out);
}

.picker__row + .picker__row {
  border-top: 1px solid var(--color-border-light);
}

.picker__row:hover {
  background: var(--color-bg-hover);
}

.picker__item {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-md);
}

.picker__text {
  display: flex;
  flex-direction: column;
  line-height: var(--line-height-normal);
}

.picker__name {
  font-size: var(--font-size-body);
  color: var(--color-text-primary);
}

.picker__meta,
.picker__summary {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.picker__summary {
  margin: 0;
}
</style>
