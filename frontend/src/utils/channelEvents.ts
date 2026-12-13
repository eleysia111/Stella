/**
 * 实时事件流（N8 §6）的解析与推导。只做纯计算，不依赖 Vue / axios，契约测试可以直接在 vm 里加载。
 *
 * - SSE 每条的 data 就是事件 envelope：{id, event, occurred_at, role_id, scope_id, data}
 * - 缺必填字段的事件丢弃并计数，不猜字段（与日志流同一口径）
 * - 页面只按 affectedResources() 刷新受影响的数据，不轮询，也不从事件里拼消息全文
 */
import type { InboundMedia } from './inboundMedia'

export type ChannelEventName =
  | 'channel.status_changed'
  | 'wechat.inbound_message'
  | 'wechat.reply_sent'
  | 'memory.written'
  | 'mood.changed'
  | 'schedule.changed'
  | 'run.log'

export interface ChannelEvent<T = Record<string, unknown>> {
  id: string
  event: ChannelEventName
  occurred_at: string
  role_id: string
  /** 按角色的事件（日程、渠道状态）为 null */
  scope_id: string | null
  data: T
}

export interface InboundData {
  message_id: string
  entity_id: string | null
  conversation_kind: 'private' | 'group'
  sender_label: string
  text: string
  truncated?: boolean
  received_at: string | null
  /** G26：这条消息里的表情、图片及能否读到（D17 补充）；旧后端缺省 */
  media?: InboundMedia[]
}

export interface ReplySentData {
  message_id: string
  source_message_ids?: string[]
  reply_id: string
  entity_id: string | null
  text_preview: string
  truncated?: boolean
  sent_at: string | null
  verified: boolean
  /** D3：重试成功的回复 */
  retried?: boolean
}

export interface RunLogData {
  level: string
  code: string
  message: string
  job_id: string | null
  message_id?: string
  /** D3：确定没发出去（WECHAT_SEND_FAILED）时才有 */
  failure_id?: string | null
  retryable?: boolean
  /** K30：未发出的一段已经自动重发过一次仍失败，才进「需要处理的回复」 */
  auto_resent?: boolean
}

/** 各事件 data 的必填字段（N8 §6 最小事件集合） */
const REQUIRED: Record<ChannelEventName, string[]> = {
  'channel.status_changed': ['status', 'reason_code', 'capabilities'],
  'wechat.inbound_message': ['message_id', 'entity_id', 'conversation_kind', 'sender_label', 'text', 'received_at'],
  'wechat.reply_sent': ['message_id', 'reply_id', 'entity_id', 'text_preview', 'sent_at', 'verified'],
  'memory.written': ['memory_id', 'kind', 'entity_id', 'source_event_id'],
  'mood.changed': ['entity_id', 'day_key', 'label', 'delta'],
  'schedule.changed': ['day_key', 'kind', 'plan_source', 'plan_revision'],
  'run.log': ['level', 'code', 'message', 'job_id']
}

export const CHANNEL_EVENT_NAMES = Object.keys(REQUIRED) as ChannelEventName[]

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

/** SSE 原始事件 → envelope；不是业务事件（stream.ready、心跳）或形状不对时返回 null */
export function parseChannelEvent(raw: { event: string; data: string }): ChannelEvent | null {
  if (!(raw.event in REQUIRED)) return null
  let value: unknown
  try {
    value = JSON.parse(raw.data)
  } catch {
    return null
  }
  if (!isObject(value) || !isObject(value.data)) return null
  if (value.event !== raw.event || typeof value.id !== 'string' || typeof value.role_id !== 'string') return null
  if (typeof value.occurred_at !== 'string') return null
  if (value.scope_id !== null && typeof value.scope_id !== 'string') return null
  const data = value.data
  if (!REQUIRED[raw.event as ChannelEventName].every(field => field in data)) return null
  return value as unknown as ChannelEvent
}

/** 页面可订阅的数据种类：收到事件只刷新这些，不全量重载 */
export type LiveResource = 'channel' | 'conversation' | 'memory' | 'social' | 'mood' | 'schedule' | 'logs'

export function affectedResources(event: ChannelEvent): LiveResource[] {
  switch (event.event) {
    case 'channel.status_changed':
      return ['channel', 'logs']
    case 'wechat.inbound_message':
    case 'wechat.reply_sent':
      return ['conversation', 'social']
    case 'memory.written':
      return ['memory', 'social']
    case 'mood.changed':
      return ['mood']
    case 'schedule.changed':
      return ['schedule']
    case 'run.log':
      return ['logs', ...(event.data.failure_id || event.data.code === 'WECHAT_SEND_UNCONFIRMED' ? ['conversation' as const] : [])]
  }
}

/**
 * 一个页面关心的事件：只看角色。D24 §7.7 起帧里的 scope_id 只表示私聊还是群聊，不再用来过滤。
 * 不能用当前 active role 代替查看中的角色（N2）。
 */
export function eventMatches(event: ChannelEvent, roleId: string) {
  return event.role_id === roleId
}

// ---------------------------------------------------------------- 第一条消息时间线

export type TimelineKind = 'listening' | 'received' | 'thinking' | 'replied' | 'failed' | 'unconfirmed'

export interface TimelineItem {
  kind: TimelineKind
  at: string | null
  /** 收到：发送人；已回复：用时（秒） */
  label?: string
  text?: string
  truncated?: boolean
  /** 收到：表情、图片 */
  media?: InboundMedia[]
  conversationKind?: 'private' | 'group'
  failureId?: string | null
  retryable?: boolean
  retried?: boolean
  elapsedSeconds?: number | null
}

const seconds = (from: string | null, to: string | null) => {
  if (!from || !to) return null
  const value = (Date.parse(to) - Date.parse(from)) / 1000
  return Number.isFinite(value) && value >= 0 ? Math.round(value) : null
}

/**
 * 指引第 5 步的时间线：只看监听开启之后的第一条入站，以及对它的回复或失败。
 * 后端的 wizard.first_message 是是否通过的权威；这里只负责把事件排成「收到 → 已回复」给人看。
 */
export function firstMessageTimeline(events: ChannelEvent[], listeningSince: string | null): TimelineItem[] {
  const items: TimelineItem[] = [{ kind: 'listening', at: listeningSince }]
  const since = listeningSince ? Date.parse(listeningSince) : null
  const inbound = events.find(event => event.event === 'wechat.inbound_message'
    && (since === null || Date.parse(event.occurred_at) >= since)) as ChannelEvent<InboundData> | undefined
  if (!inbound) return items
  const messageId = inbound.data.message_id
  items.push({
    kind: 'received',
    at: inbound.data.received_at ?? inbound.occurred_at,
    label: inbound.data.sender_label,
    text: inbound.data.text,
    truncated: inbound.data.truncated === true,
    media: Array.isArray(inbound.data.media) ? inbound.data.media : [],
    conversationKind: inbound.data.conversation_kind
  })
  const related = (event: ChannelEvent) => {
    const data = event.data as Partial<ReplySentData & RunLogData>
    return data.message_id === messageId || (data.source_message_ids ?? []).includes(messageId)
  }
  const reply = events.find(event => event.event === 'wechat.reply_sent' && related(event)
    && (event.data as unknown as ReplySentData).verified === true) as ChannelEvent<ReplySentData> | undefined
  if (reply) {
    items.push({
      kind: 'replied',
      at: reply.data.sent_at ?? reply.occurred_at,
      text: reply.data.text_preview,
      truncated: reply.data.truncated === true,
      retried: reply.data.retried === true,
      elapsedSeconds: seconds(inbound.data.received_at ?? inbound.occurred_at, reply.data.sent_at ?? reply.occurred_at)
    })
    return items
  }
  const failures = events.filter(event => event.event === 'run.log' && related(event)
    && ['WECHAT_SEND_FAILED', 'WECHAT_SEND_UNCONFIRMED'].includes(String(event.data.code))) as unknown as ChannelEvent<RunLogData>[]
  const failure = failures[failures.length - 1]
  if (failure) {
    const unconfirmed = failure.data.code === 'WECHAT_SEND_UNCONFIRMED'
    items.push({
      kind: unconfirmed ? 'unconfirmed' : 'failed',
      at: failure.occurred_at,
      failureId: unconfirmed ? null : failure.data.failure_id ?? null,
      retryable: !unconfirmed && failure.data.retryable === true && Boolean(failure.data.failure_id)
    })
    return items
  }
  items.push({ kind: 'thinking', at: inbound.occurred_at, conversationKind: inbound.data.conversation_kind })
  return items
}

// ---------------------------------------------------------------- 可重试的回复失败

export interface ReplyFailure {
  failureId: string
  messageId: string | null
  scopeId: string | null
  at: string
  retryable: boolean
  /** G28：已自动重发过一次 */
  autoResent: boolean
}

/**
 * 渠道页「需要处理的回复」：WECHAT_SEND_FAILED 且带 failure_id 的才列出（D3）。
 * 之后同一条消息已有确认的回复（含重试成功）、或渠道停下来，这条失败就不再列出；
 * 结果不明（WECHAT_SEND_UNCONFIRMED）可能已经发出，不给重试。
 */
export function openReplyFailures(events: ChannelEvent[]): ReplyFailure[] {
  const open = new Map<string, ReplyFailure>()
  for (const event of events) {
    if (event.event === 'run.log') {
      const data = event.data as unknown as RunLogData
      if (data.code === 'WECHAT_SEND_FAILED' && data.failure_id) {
        open.set(data.failure_id, {
          failureId: data.failure_id,
          messageId: data.message_id ?? null,
          scopeId: event.scope_id,
          at: event.occurred_at,
          retryable: data.retryable === true,
          autoResent: data.auto_resent === true
        })
      }
    } else if (event.event === 'wechat.reply_sent') {
      const data = event.data as unknown as ReplySentData
      if (data.verified !== true) continue
      const ids = new Set([data.message_id, ...(data.source_message_ids ?? [])])
      for (const [key, item] of open) if (item.messageId && ids.has(item.messageId)) open.delete(key)
    } else if (event.event === 'channel.status_changed') {
      const status = String(event.data.status)
      if (['disconnected', 'stopping', 'failed'].includes(status)) open.clear()
    }
  }
  return [...open.values()]
}
