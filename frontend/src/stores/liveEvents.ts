import { defineStore } from 'pinia'
import { ref } from 'vue'
import { openApiEventStream } from '@/api/transport'
import type { SseHttpError, SseState } from '@/utils/sse'
import { affectedResources, parseChannelEvent, type ChannelEvent, type LiveResource } from '@/utils/channelEvents'

/**
 * 角色事件流（N8 §6 `GET /v1/events/stream?role_id=`）。整个应用对同一角色只开一条连接，按订阅分发。
 *
 * - 有订阅者才连接，最后一个订阅者离开就断开；换角色时重连，不能用 active role 代替请求的角色
 * - 断线按 Last-Event-ID 续接；游标过期（410 EVENT_CURSOR_EXPIRED 或流内 stream.error）时去掉游标重连，
 *   并通知订阅者 resync，由各页面重新读当前状态。不退回轮询消息全文
 * - 最近事件留一小段（recent），给指引时间线和渠道页「需要处理的回复」用
 */

export interface LiveSubscriber {
  /** 只关心这些数据种类；不给就是全部 */
  resources?: LiveResource[]
  onEvent?: (event: ChannelEvent, resources: LiveResource[]) => void
  /** 游标过期或重新连上后，需要重新读当前状态 */
  onResync?: () => void
}

const RECENT_LIMIT = 200

export const useLiveEventsStore = defineStore('liveEvents', () => {
  const roleId = ref<string | null>(null)
  const state = ref<SseState | 'idle'>('idle')
  const lastError = ref<unknown>(null)
  const recent = ref<ChannelEvent[]>([])
  const dropped = ref(0)

  const subscribers = new Set<LiveSubscriber>()
  let handle: { close(): void; readonly lastEventId: string | null } | null = null
  let cursor: string | null = null
  /** 每次重开连接加一；旧连接晚到的回调一律丢弃 */
  let connection = 0

  function dispatch(event: ChannelEvent) {
    const resources = affectedResources(event)
    for (const subscriber of subscribers) {
      if (subscriber.resources && !subscriber.resources.some(item => resources.includes(item))) continue
      subscriber.onEvent?.(event, resources)
    }
  }

  function resync() {
    for (const subscriber of subscribers) subscriber.onResync?.()
  }

  function close() {
    connection++
    handle?.close()
    handle = null
    state.value = 'idle'
  }

  function open(fromCursor: string | null) {
    const role = roleId.value
    if (!role) return
    handle?.close()
    const generation = ++connection
    const query = new URLSearchParams({ role_id: role })
    handle = openApiEventStream(`/v1/events/stream?${query.toString()}`, {
      lastEventId: fromCursor,
      delays: [1000, 2000, 5000],
      maxRetries: 6,
      onEvent: raw => {
        if (generation !== connection) return
        if (raw.event === 'stream.error') return expire()
        if (raw.event === 'stream.ready') return
        const event = parseChannelEvent(raw)
        if (!event) {
          dropped.value++
          return
        }
        if (event.role_id !== roleId.value) return
        cursor = event.id
        recent.value = [...recent.value.slice(-(RECENT_LIMIT - 1)), event]
        dispatch(event)
      },
      onStateChange: (next, error) => {
        if (generation !== connection) return
        const status = (error as SseHttpError | undefined)?.response?.status
        if (next === 'reconnecting' && status === 410) return expire()
        const wasDown = state.value === 'reconnecting'
        state.value = next
        if (error) lastError.value = error
        if (next === 'open') {
          lastError.value = null
          if (wasDown) resync()
        }
      }
    })
  }

  /** 游标超出保留期：丢掉游标从头连，页面重读当前状态 */
  function expire() {
    cursor = null
    recent.value = []
    open(null)
    resync()
  }

  function subscribe(role: string, subscriber: LiveSubscriber): () => void {
    if (roleId.value !== role) {
      close()
      roleId.value = role
      cursor = null
      recent.value = []
    }
    subscribers.add(subscriber)
    if (!handle) open(cursor)
    return () => {
      subscribers.delete(subscriber)
      if (subscribers.size === 0) close()
    }
  }

  /** 断开后由用户手动重连（进入 degraded / failed 之后） */
  function reconnect() {
    if (subscribers.size === 0 || !roleId.value) return
    open(cursor)
  }

  return { roleId, state, lastError, recent, dropped, subscribe, reconnect }
})
