<template>
  <div class="thought-pool">
    <div class="thought-pool__toolbar">
      <StellaSegmented v-model="status" :options="statusOptions" size="sm" ariaLabel="按分享状态筛选" />
      <StellaButton size="sm" variant="ghost" :loading="loading" @click="load">刷新</StellaButton>
    </div>

    <StellaSkeleton v-if="loading && !items" :rows="3" />
    <StellaInlineError v-else-if="error && !items" :error="error" :retry="load" />
    <template v-else-if="items">
      <StellaInlineError v-if="error" :error="error" :retry="load" />
      <StellaEmpty
        v-if="!items.length"
        size="sm"
        illustration="search"
        :title="status ? `没有「${statusLabel}」的内容` : '念头池还是空的'"
        :description="status ? '换个筛选看看。' : '有人在微信里发链接给她、她读到了正文，或者她自己在 B 站看了视频，都会记一句想法在这里，留 7 天。'"
      />
      <ul v-else class="thought-pool__list" :aria-busy="loading || undefined" aria-label="念头池">
        <li v-for="item in items" :key="item.thought_id" class="thought-card" :class="{ 'is-expired': item.status === 'expired' }">
          <div class="thought-card__head">
            <StellaBadge v-if="item.source === 'bilibili'" status="info" :text="thoughtSourceText(item.source)" />
            <StellaBadge v-else :text="thoughtSourceText(item.source)" />
            <StellaBadge v-if="STATUS_TONE[item.status]" :status="STATUS_TONE[item.status]!" :text="THOUGHT_STATUS_TEXT[item.status] ?? item.status" />
            <StellaBadge v-else :text="THOUGHT_STATUS_TEXT[item.status] ?? item.status" />
            <StellaBadge v-if="thoughtWatchedText(item.watched)" tone="neutral" :text="thoughtWatchedText(item.watched)!" />
          </div>
          <p class="thought-card__title">{{ item.title || '（没有标题）' }}</p>
          <p class="thought-card__thought">{{ item.thought }}</p>
          <div class="thought-card__link">
            <span class="thought-card__url" :title="item.url">{{ item.url }}</span>
            <StellaButton size="sm" variant="text" :icon="CopyDocument" @click="copy(item.url)">复制链接</StellaButton>
          </div>
          <p class="thought-card__meta">{{ thoughtMetaText(item) }}</p>
        </li>
      </ul>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CopyDocument } from '@element-plus/icons-vue'
import { StellaBadge, StellaButton, StellaEmpty, StellaInlineError, StellaSegmented, StellaSkeleton, feedback } from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { SURFING_LIMITS, surfingService, type Thought, type ThoughtStatus } from '@/api/surfing'
import { THOUGHT_STATUS_TEXT, thoughtMetaText, thoughtSourceText, thoughtWatchedText } from '@/utils/surfingPresentation'

/**
 * 念头池（D27 §1、§5）：她读了什么、怎么想的、原链接、有没有分享出去。
 * 列表不含正文摘录和联系人（接口本来就不给）。网址是清洗后的；桌面端没有打开外部浏览器的插件，所以给「复制链接」。
 */
const props = defineProps<{ roleId: string; counts: Record<ThoughtStatus, number> | null }>()

const STATUS_TONE: Partial<Record<string, 'success' | 'warning'>> = { pending: 'warning', shared: 'success' }

const status = ref<ThoughtStatus | ''>('')
const items = ref<Thought[] | null>(null)
const loading = ref(false)
const error = ref<RequestFailure | null>(null)
let controller: AbortController | null = null

const count = (key: ThoughtStatus) => (props.counts ? `（${props.counts[key] ?? 0}）` : '')
const statusOptions = computed(() => [
  { value: '', label: '全部' },
  { value: 'pending', label: `还没分享${count('pending')}` },
  { value: 'shared', label: `分享过${count('shared')}` },
  { value: 'expired', label: `已过期${count('expired')}` }
])
const statusLabel = computed(() => (status.value ? THOUGHT_STATUS_TEXT[status.value] : ''))

async function load() {
  controller?.abort()
  const current = (controller = new AbortController())
  loading.value = true
  try {
    items.value = await surfingService.thoughts(props.roleId, { status: status.value || null, limit: SURFING_LIMITS.thoughts }, current.signal)
    error.value = null
  } catch (caught) {
    if (isCanceled(caught)) return
    error.value = requestFailure(caught)
  } finally {
    if (controller === current) loading.value = false
  }
}

async function copy(url: string) {
  try {
    await navigator.clipboard.writeText(url)
    feedback.success('链接已复制')
  } catch (cause) {
    feedback.error(`复制失败：${cause instanceof Error ? cause.message : String(cause)}`)
  }
}

watch(() => props.roleId, () => {
  items.value = null
  void load()
})
watch(status, () => void load())
load()

onBeforeUnmount(() => controller?.abort())
defineExpose({ reload: load })
</script>

<style scoped>
.thought-pool {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.thought-pool__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.thought-pool__list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  margin: 0;
  padding: 0;
  list-style: none;
}

.thought-card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding: var(--spacing-md);
  border: 1px solid var(--card-line);
  border-radius: var(--radius-lg);
  background: var(--color-bg-primary);
}

.thought-card.is-expired {
  background: var(--color-bg-tertiary);
}

.thought-card__head {
  display: flex;
  gap: var(--spacing-sm);
}

.thought-card__title {
  margin: 0;
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.thought-card__thought {
  margin: 0;
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.thought-card__link {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  min-width: 0;
}

.thought-card__url {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.thought-card__meta {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
