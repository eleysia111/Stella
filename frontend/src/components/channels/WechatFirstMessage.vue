<template>
  <div class="first">
    <div class="first__head">
      <p class="first__label">时间线（来自事件流，不轮询）</p>
      <StellaStatusLight :status="liveLight.status" :label="liveLight.label" />
    </div>

    <ol class="first__timeline" aria-live="polite">
      <li v-for="(item, index) in shown" :key="`${item.kind}-${index}`" class="first__step" :class="`is-${item.kind}`">
        <ElIcon class="first__icon" aria-hidden="true"><component :is="ICONS[item.kind]" /></ElIcon>
        <div class="first__body">
          <p class="first__title">
            {{ TITLES[item.kind] }}
            <span class="first__meta">{{ metaOf(item) }}</span>
          </p>
          <p v-if="item.kind === 'listening'" class="first__hint">等白名单会话里的新消息……</p>
          <p v-if="item.kind === 'received' && (item.text || item.media?.length)" class="first__bubble first__bubble--in">
            <template v-if="item.text">{{ item.text }}<span v-if="item.truncated">……（只显示前 500 字）</span></template>
            <!-- G26：表情、图片只显示占位，没读到的悬停看原因，不显示原始 XML -->
            <StellaTooltip
              v-for="(media, mediaIndex) in item.media ?? []"
              :key="mediaIndex"
              :content="isMediaReadable(media) ? '读到了，已交给伴侣看' : mediaReasonText(media.reason)"
            >
              <span class="first__media" :class="{ 'is-unread': !isMediaReadable(media) }" tabindex="0">{{ mediaPlaceholder(media) }}</span>
            </StellaTooltip>
          </p>
          <p v-if="item.kind === 'received' && !item.text && !item.media?.length" class="first__hint">消息内容在刷新前已收到，可以到伴侣社交页查看。</p>
          <p v-if="item.kind === 'replied' && item.text" class="first__bubble first__bubble--out">{{ item.text }}</p>
          <p v-if="item.kind === 'replied' && !item.text" class="first__hint">回复已发出并确认。</p>
        </div>
      </li>
    </ol>

    <!-- 侧边状态：超时、回复失败、结果不明、群里没被叫到 -->
    <StellaAlert
      v-if="error === 'WECHAT_FIRST_MESSAGE_TIMEOUT'"
      type="info"
      title="等了 10 分钟还没收到"
      description="确认手机发出的会话在白名单里，并且电脑上的微信也收到了这条消息。渠道照常在运行。"
    />
    <div v-if="error === 'WECHAT_FIRST_MESSAGE_TIMEOUT'" class="first__actions">
      <StellaButton variant="secondary" size="sm" :loading="restarting" @click="emit('restart-wait')">再等一次</StellaButton>
      <StellaButton variant="assist" size="sm" @click="emit('open-logs')">查看运行日志</StellaButton>
      <StellaButton variant="text" size="sm" @click="emit('back-to-allowlist')">回到选择会话</StellaButton>
    </div>

    <template v-if="failed">
      <StellaAlert
        type="error"
        title="收到了，但回复没有发出去"
        :description="failedDescription"
      />
      <div class="first__actions">
        <StellaButton
          variant="secondary"
          size="sm"
          :loading="retrying"
          :disabled="!failed.retryable || retryExhausted"
          @click="failed.failureId && emit('retry-reply', failed.failureId)"
        >
          重试这条回复
        </StellaButton>
        <StellaButton variant="assist" size="sm" @click="emit('open-logs')">查看运行日志</StellaButton>
      </div>
      <StellaInlineError v-if="retryError" :error="retryError" />
    </template>

    <template v-if="unconfirmed">
      <StellaAlert
        type="warning"
        title="回复发出后没能确认"
        description="这条回复可能已经发出，为避免重复，已停止后续发送，也不能重试。检查电脑上的微信后，到微信渠道页重启渠道。"
      />
      <div class="first__actions">
        <StellaButton variant="secondary" size="sm" @click="emit('open-channel')">去微信渠道页</StellaButton>
        <StellaButton variant="assist" size="sm" @click="emit('open-logs')">查看运行日志</StellaButton>
      </div>
    </template>

    <StellaAlert
      v-if="groupWaiting"
      type="warning"
      title="收到了，但还没有回复"
      description="这条消息来自群聊。群里只在被 @ 或叫到她名字时回复，可以在群里 @ 她再试一次，或者用联系人私聊。"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElIcon } from 'element-plus'
import { Bottom, ChatDotRound, CircleCheck, CircleClose, Top, WarningFilled } from '@element-plus/icons-vue'
import { StellaAlert, StellaButton, StellaInlineError, StellaStatusLight, StellaTooltip } from '@/components/ui'
import type { TimelineItem, TimelineKind } from '@/utils/channelEvents'
import type { SseState } from '@/utils/sse'
import { formatProjectDateTime } from '@/utils/time'
import { isMediaReadable, mediaPlaceholder, mediaReasonText } from '@/utils/inboundMedia'

/**
 * 指引第 5 步：用手机发一句话，界面经事件流实时显示「收到 → 已回复」（N8 §5 first_message）。
 * 通过与否以后端 wizard.first_message 为准；这里只把事件排成时间线。
 * 回复失败且确定没发出时给「重试这条回复」（第三稿 D3）；结果不明的不给重试。
 */
const props = withDefaults(defineProps<{
  timeline: TimelineItem[]
  /** 后端的进度：刷新后事件流不补历史，靠它补上「已收到 / 已回复」 */
  progress: { received: boolean; replied: boolean } | null
  error: string | null
  companionName: string
  streamState: SseState | 'idle'
  retrying?: boolean
  retryError?: unknown
  retryExhausted?: boolean
  restarting?: boolean
}>(), { retrying: false, retryExhausted: false, restarting: false })

const emit = defineEmits<{
  'retry-reply': [failureId: string]
  'restart-wait': []
  'open-logs': []
  'open-channel': []
  'back-to-allowlist': []
}>()

const ICONS: Record<TimelineKind, unknown> = {
  listening: CircleCheck, received: Bottom, thinking: ChatDotRound, replied: Top, failed: CircleClose, unconfirmed: WarningFilled
}
const TITLES = computed<Record<TimelineKind, string>>(() => ({
  listening: '监听已开启',
  received: '收到',
  thinking: `${props.companionName}正在想怎么回`,
  replied: '已回复',
  failed: '回复没有发出',
  unconfirmed: '回复结果不明'
}))

/** 事件流不补历史：刷新后后端说已收到 / 已回复，但本页没见到对应事件时补一行 */
const shown = computed<TimelineItem[]>(() => {
  const items = [...props.timeline]
  const kinds = new Set(items.map(item => item.kind))
  if (props.progress?.received && !kinds.has('received')) items.push({ kind: 'received', at: null })
  if (props.progress?.replied && !kinds.has('replied')) {
    const index = items.findIndex(item => item.kind === 'thinking')
    if (index >= 0) items.splice(index, 1)
    items.push({ kind: 'replied', at: null })
  }
  return items
})

const failed = computed(() => shown.value.find(item => item.kind === 'failed') ?? null)
const unconfirmed = computed(() => shown.value.some(item => item.kind === 'unconfirmed') || props.error === 'WECHAT_SEND_UNCONFIRMED')
const failedDescription = computed(() => {
  if (props.retryExhausted) return '这条回复已经重试了 3 次。消息已经记下，她会在下一次收到消息时继续。'
  if (!failed.value?.retryable) return '这条回复不能重试了。消息已经记下，她会在下一次收到消息时继续。'
  return '消息已经记下。可以原样重发这一条（不会重新生成内容），每条最多重试 3 次。'
})

/** 群里没被 @ 时不会回复：收到群消息后 20 秒还在「正在想」，给出提示 */
const now = ref(Date.now())
const timer = setInterval(() => { now.value = Date.now() }, 5000)
onBeforeUnmount(() => clearInterval(timer))
const groupWaiting = computed(() => {
  const thinking = shown.value.find(item => item.kind === 'thinking')
  return Boolean(thinking && thinking.conversationKind === 'group' && thinking.at && now.value - Date.parse(thinking.at) > 20000)
})
watch(() => props.timeline.length, () => { now.value = Date.now() })

const liveLight = computed(() => {
  switch (props.streamState) {
    case 'open': return { status: 'ok' as const, label: '实时连接中' }
    case 'connecting':
    case 'reconnecting': return { status: 'unknown' as const, label: '正在连接实时更新' }
    case 'degraded':
    case 'failed': return { status: 'error' as const, label: '实时更新已断开' }
    default: return { status: 'offline' as const, label: '实时更新未开启' }
  }
})

function metaOf(item: TimelineItem) {
  const time = item.at ? formatProjectDateTime(new Date(item.at), { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }) : ''
  if (item.kind === 'received' && item.label) return `${item.label} · ${time}`
  if (item.kind === 'replied') {
    const parts = [time, item.elapsedSeconds != null ? `用时 ${item.elapsedSeconds} 秒` : '', item.retried ? '重试后发出' : '']
    return parts.filter(Boolean).join(' · ')
  }
  return time
}
</script>

<style scoped>
.first {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.first__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.first__label {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.first__timeline {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.first__step {
  display: flex;
  gap: var(--spacing-md);
}

.first__icon {
  flex: none;
  width: 24px;
  height: 24px;
  border: 1px solid var(--color-success);
  border-radius: var(--radius-full);
  color: var(--color-success);
}

.first__step.is-received .first__icon,
.first__step.is-thinking .first__icon {
  border-color: var(--color-primary-cyan);
  color: var(--color-primary-cyan);
}

.first__step.is-failed .first__icon {
  border-color: var(--color-error);
  color: var(--color-error);
}

.first__step.is-unconfirmed .first__icon {
  border-color: var(--color-warning);
  color: var(--color-warning);
}

.first__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
  flex: 1;
}

.first__title {
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.first__meta {
  margin-left: var(--spacing-sm);
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-regular);
  color: var(--color-text-tertiary);
}

.first__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.first__bubble {
  margin: 0;
  padding: var(--spacing-sm) var(--spacing-md);
  border-radius: var(--radius-md);
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-primary);
  overflow-wrap: anywhere;
}

.first__bubble--in {
  border: 1px solid var(--color-primary-tint-line);
  background: var(--color-primary-tint);
}

.first__bubble--out {
  border: 1px solid var(--color-border-light);
  background: var(--color-bg-tertiary);
}

.first__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
}

/* G26：表情、图片占位；没读到的用辅助色加虚线下划线，提示可以悬停看原因 */
.first__media {
  margin-left: var(--spacing-xs);
  color: var(--color-text-secondary);
}

.first__media:first-child {
  margin-left: 0;
}

.first__media.is-unread {
  color: var(--color-text-tertiary);
  text-decoration: underline dotted;
  cursor: help;
}
</style>
