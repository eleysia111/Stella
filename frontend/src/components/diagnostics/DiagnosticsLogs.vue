<template>
  <section class="logs" aria-label="日志">
    <div class="logs__toolbar">
      <StellaSegmented v-model="source" :options="SOURCE_OPTIONS" ariaLabel="日志来源" />
      <div class="logs__levels">
        <StellaSelect
          v-model="levels"
          :options="LEVEL_OPTIONS"
          multiple
          clearable
          size="sm"
          aria-label="日志级别"
          :placeholder="source === 'audit' ? '操作日志没有级别' : '全部级别'"
          :disabled="source === 'audit'"
        />
      </div>
      <div class="logs__search">
        <StellaSearchInput v-model="keyword" placeholder="搜索内容、动作或 request_id" aria-label="搜索日志" />
      </div>
      <StellaSwitch v-model="paused" label="暂停滚动" />
      <StellaButton size="sm" variant="text" :disabled="!entries.length" @click="tail.clear()">清屏</StellaButton>
      <span class="logs__connection" aria-live="polite">
        <StellaStatusLight :status="connection.status" :label="connection.label" :detail="connection.detail" />
      </span>
    </div>

    <p v-if="levelHint" class="logs__hint">{{ levelHint }}</p>

    <div v-if="mode === 'polling'" class="logs__banner">
      <StellaAlert
        type="warning"
        title="实时连接已中断，改为每 5 秒刷新"
        description="页面会继续显示新日志。服务恢复后点「重新连接」回到实时。"
      />
      <StellaButton size="sm" @click="tail.resume()">重新连接</StellaButton>
    </div>
    <div v-else-if="mode === 'failed' && entries.length" class="logs__banner">
      <StellaInlineError :error="snapshot?.error" :retry="() => tail.resume()" />
    </div>
    <StellaInlineError v-if="mode === 'polling' && snapshot?.error && entries.length" :error="snapshot.error" />

    <div ref="scroller" class="logs__view" tabindex="0" aria-label="日志列表">
      <StellaSkeleton v-if="mode === 'loading' && !entries.length" :rows="8" />
      <StellaInlineError v-else-if="mode === 'failed' && !entries.length" :error="snapshot?.error" :retry="() => tail.start()" />
      <template v-else>
        <div class="logs__history">
          <span v-if="snapshot?.atCapacity" class="logs__hint">已显示 {{ MAX_ENTRIES }} 条（上限），更早的日志请到「导出」下载。</span>
          <span v-else-if="snapshot?.historyExhausted && entries.length" class="logs__hint">没有更早的日志了</span>
          <StellaButton
            v-else-if="entries.length || snapshot?.lastEventId !== null"
            size="sm"
            variant="text"
            :loading="snapshot?.loadingOlder"
            @click="loadOlder"
          >
            加载更早的日志
          </StellaButton>
        </div>

        <StellaEmpty
          v-if="!entries.length"
          size="sm"
          :title="filtered ? '没有符合条件的日志' : '还没有日志'"
          :description="filtered ? '换个筛选条件试试。' : '新日志会自动出现在这里。'"
        />
        <ol v-else class="logs__list">
          <li
            v-for="row in rows"
            :key="row.key"
            class="logs__row"
            :class="{ 'is-error': row.view.isError }"
            role="button"
            tabindex="0"
            :aria-label="`${row.time} ${row.view.badge} ${row.view.source} ${row.message}`"
            @click="selected = row.entry"
            @keydown.enter.prevent="selected = row.entry"
            @keydown.space.prevent="selected = row.entry"
          >
            <time class="logs__time" :datetime="row.entry.occurred_at">{{ row.time }}</time>
            <span class="logs__badge">
              <StellaBadge v-if="row.view.tone" :status="row.view.tone" :text="row.view.badge" />
              <StellaBadge v-else tone="neutral" :text="row.view.badge" />
            </span>
            <span class="logs__source">{{ row.view.source }}</span>
            <span class="logs__message" :title="row.message">{{ row.message }}</span>
          </li>
        </ol>
      </template>
    </div>

    <p v-if="snapshot?.rejected" class="logs__hint">
      有 {{ snapshot.rejected }} 条日志的格式不符合契约，没有显示。
    </p>
    <p v-if="snapshot?.lost" class="logs__hint">
      有 {{ snapshot.lost }} 条日志在送达前已不可用（服务重启或缓冲已满），无法补回。
    </p>

    <LogDetailDrawer :entry="selected" @close="selected = null" />
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaInlineError,
  StellaSearchInput,
  StellaSegmented,
  StellaSelect,
  StellaSkeleton,
  StellaStatusLight,
  StellaSwitch,
  type StellaOptionValue
} from '@/components/ui'
import LogDetailDrawer from './LogDetailDrawer.vue'
import {
  LOG_LEVEL_LABELS,
  describeLogEntry,
  diagnosticsService,
  parseLogEvent,
  type LogEntry,
  type LogLevel,
  type LogQuery,
  type LogStreamFilter
} from '@/api/diagnostics'
import { LOG_TAIL_DEFAULTS, createLogTail, type LogTailSnapshot } from '@/utils/logTail'
import { formatProjectDateTime } from '@/utils/time'

/**
 * 日志 Tab（规划 §5.8）。筛选条件全部交给后端；实时、重连、降级、内存上限在 utils/logTail.ts。
 * active=false（切到别的 Tab）或页面不可见时断开，回来时从最后的 id 续上。
 */
const props = defineProps<{ active: boolean }>()

const MAX_ENTRIES = LOG_TAIL_DEFAULTS.maxEntries
const SOURCE_OPTIONS = [
  { label: '全部', value: 'all' },
  { label: '运行日志', value: 'runtime' },
  { label: '操作日志', value: 'audit' }
]
const LEVEL_OPTIONS = (Object.keys(LOG_LEVEL_LABELS) as LogLevel[]).map(value => ({ label: LOG_LEVEL_LABELS[value], value }))

const source = ref<StellaOptionValue>('all')
const levels = ref<LogLevel[]>([])
const keyword = ref('')
const paused = ref(false)
const selected = ref<LogEntry | null>(null)
const scroller = ref<HTMLElement | null>(null)

const query = computed<LogQuery>(() => ({
  source: source.value === 'all' ? null : (source.value as LogStreamFilter),
  levels: source.value === 'audit' ? [] : levels.value,
  q: keyword.value
}))
const filtered = computed(() => Boolean(query.value.source || query.value.levels?.length || query.value.q?.trim()))
const levelHint = computed(() =>
  levels.value.length && source.value === 'all' ? '选了级别时只显示运行日志（操作日志没有级别）。' : ''
)

const snapshot = shallowRef<LogTailSnapshot<LogEntry> | null>(null)
const tail = createLogTail<LogEntry>({
  openStream: handlers => diagnosticsService.openLogStream(query.value, handlers),
  fetchPage: ({ beforeId, pageSize, signal }) => diagnosticsService.listLogs(query.value, { pageSize, beforeId }, signal),
  parse: parseLogEvent,
  onChange: next => {
    snapshot.value = next
  }
})

const mode = computed(() => snapshot.value?.mode ?? 'idle')
const entries = computed(() => snapshot.value?.entries ?? [])

function timeOf(value: string) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return formatProjectDateTime(date, {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
  })
}

function auditDetail(detail: Record<string, unknown>) {
  return Object.entries(detail).map(([key, value]) => `${key}=${String(value)}`).join(' · ')
}

const rows = computed(() =>
  entries.value.map(entry => {
    const view = describeLogEntry(entry)
    const extra = entry.stream === 'audit' ? auditDetail(entry.detail) : ''
    return {
      key: `${entry.stream}-${entry.id}`,
      entry,
      time: timeOf(entry.occurred_at),
      view,
      message: extra ? `${view.message} · ${extra}` : view.message
    }
  })
)

const connection = computed<{ status: 'ok' | 'warn' | 'error' | 'offline' | 'unknown'; label: string; detail: string }>(() => {
  const snap = snapshot.value
  switch (snap?.mode) {
    case 'live':
      return { status: 'ok', label: '实时', detail: '' }
    case 'reconnecting':
      return {
        status: 'warn',
        label: '正在重新连接',
        detail: [
          snap.reconnectAttempt ? `第 ${snap.reconnectAttempt} 次` : '',
          snap.nextDelayMs ? `${snap.nextDelayMs / 1000} 秒后` : ''
        ].filter(Boolean).join('，')
      }
    case 'polling':
      return { status: 'warn', label: '每 5 秒刷新', detail: '实时连接已中断' }
    case 'paused':
      return { status: 'offline', label: '已暂停', detail: '页面不在前台' }
    case 'failed':
      return { status: 'error', label: '连接失败', detail: '' }
    case 'loading':
    case 'connecting':
      return { status: 'unknown', label: '正在连接', detail: '' }
    default:
      return { status: 'offline', label: '未连接', detail: '' }
  }
})

// ---------------------------------------------------------------- 滚动

let keepScroll = false

watch(entries, async () => {
  if (paused.value || keepScroll) return
  await nextTick()
  const el = scroller.value
  if (el) el.scrollTop = el.scrollHeight
})

/** 往上翻历史：保持当前视口位置，并暂停自动滚动，免得新日志把视口拉回底部 */
async function loadOlder() {
  const el = scroller.value
  const before = el?.scrollHeight ?? 0
  paused.value = true
  keepScroll = true
  await tail.loadOlder()
  await nextTick()
  if (el) el.scrollTop += el.scrollHeight - before
  keepScroll = false
}

// ---------------------------------------------------------------- 生命周期

let started = false

function pageVisible() {
  return typeof document === 'undefined' || document.visibilityState !== 'hidden'
}

function activate() {
  if (!props.active || !pageVisible()) return
  if (!started) {
    started = true
    void tail.start()
  } else {
    tail.resume()
  }
}

function onVisibility() {
  if (pageVisible()) activate()
  else tail.suspend()
}

watch(() => props.active, active => (active ? activate() : tail.suspend()))

// 筛选条件变化：清空重新加载（筛选在后端做，前端不过滤）
watch(query, () => {
  if (!started) return
  if (props.active && pageVisible()) void tail.start()
  else started = false
}, { deep: true })

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibility)
  activate()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibility)
  tail.stop()
})
</script>

<style scoped>
.logs {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.logs__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-md);
}

.logs__levels {
  width: 200px;
}

.logs__search {
  width: 260px;
}

.logs__connection {
  margin-left: auto;
}

.logs__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.logs__banner {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

.logs__banner > :first-child {
  flex: 1;
}

/* 长文本阅读区用实色底，不用毛玻璃（DESIGN.md「明确仍未采纳」） */
.logs__view {
  height: 560px;
  overflow-y: auto;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-secondary);
}

.logs__view:focus-visible {
  outline: var(--focus-ring);
  outline-offset: -1px;
}

.logs__history {
  display: flex;
  justify-content: center;
  padding: var(--spacing-sm);
}

.logs__list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.logs__row {
  display: grid;
  grid-template-columns: 136px 56px 96px minmax(0, 1fr);
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-xs) var(--spacing-md);
  border-left: 2px solid transparent;
  line-height: var(--line-height-normal);
  cursor: pointer;
  transition: background-color var(--transition-fast) var(--easing-ease-out);
}

.logs__row + .logs__row {
  border-top: 1px solid var(--color-border-light);
}

.logs__row:hover {
  background: var(--color-bg-hover);
}

.logs__row:focus-visible {
  outline: var(--focus-ring);
  outline-offset: -1px;
}

/* 错误行只加左侧 2px 红色竖条，不做整行红底（规划 §5.8） */
.logs__row.is-error {
  border-left-color: var(--color-error);
}

.logs__time {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-code);
  color: var(--color-text-tertiary);
}

.logs__source {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.logs__message {
  overflow: hidden;
  color: var(--color-text-primary);
  white-space: nowrap;
  text-overflow: ellipsis;
}
</style>
