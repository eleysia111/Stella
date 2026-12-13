/**
 * 诊断页「日志」Tab 的实时跟随逻辑（规划 §5.8）。不依赖 Vue / axios，契约测试可以直接在 vm 里加载。
 *
 * - 先拉一页最新日志，再以其中最大的 id 作为 Last-Event-ID 打开 SSE，不丢不重。
 * - 断线退避 1 → 2 → 5 秒；这 3 次重连都失败后降级，改为每 5 秒拉一次分页（只合并比游标新的条目）。
 * - 页面不可见时 suspend()：断开流、停止轮询；回来时 resume() 从最后的 id 续上（降级过也重新试一次实时）。
 * - 内存最多 500 条，超出丢最旧的；往上翻历史用 before_id 分页，到上限就不再加载（更早的走导出）。
 * - 401 / 403 / 404 / 422 由 sse.ts 判为不可重试，这里进入 failed，不降级为轮询（轮询也会同样失败）。
 * - `event: gap` 表示一段 id 已经不可用（缓冲覆盖、服务重启等，DIAGNOSTICS-LOGS-CONTRACT.md）：
 *   计入 lost、把游标推进到 through_id，不当作日志，也不算格式错误。
 */

import type { SseEvent, SseState } from './sse'

export const LOG_TAIL_DEFAULTS = {
  reconnectDelays: [1000, 2000, 5000],
  maxFailures: 3,
  pollIntervalMs: 5000,
  maxEntries: 500,
  pageSize: 100
}

export type LogTailMode =
  | 'idle'
  | 'loading'
  | 'connecting'
  | 'live'
  | 'reconnecting'
  | 'polling'
  | 'paused'
  | 'failed'
  | 'stopped'

export interface TailEntry {
  id: number
}

export interface TailPage<T> {
  /** 后端顺序：按 id 倒序（最新在前） */
  items: T[]
  rejected: number
}

export interface TailStreamHandlers {
  lastEventId: string | null
  delays: number[]
  maxRetries: number
  onEvent: (event: SseEvent) => void
  onStateChange: (state: SseState, error?: unknown) => void
  onDegrade: (error: unknown) => void
}

export interface LogTailDeps<T extends TailEntry> {
  openStream(handlers: TailStreamHandlers): { close(): void }
  fetchPage(options: { beforeId: number | null; pageSize: number; signal: AbortSignal }): Promise<TailPage<T>>
  /** SSE data → 条目；不符合契约返回 null（计入 rejected，不猜字段） */
  parse(data: string): T | null
  onChange(snapshot: LogTailSnapshot<T>): void
  setInterval?: (handler: () => void, ms: number) => unknown
  clearInterval?: (timer: unknown) => void
}

export interface LogTailSnapshot<T> {
  mode: LogTailMode
  /** 按 id 升序（最旧在前），界面自上而下显示，新条目追加在底部 */
  entries: readonly T[]
  rejected: number
  /** 服务端用 gap 事件报告的、送达前已不可用的日志条数 */
  lost: number
  /** 当前这一轮连续失败了几次（live 时归零；服务端正常结束流后的续连不算失败，为 0） */
  reconnectAttempt: number
  /** 下一次重连前等待的毫秒数；不在重连中为 null */
  nextDelayMs: number | null
  /** failed 的原因、初次加载失败、或降级后最近一次轮询失败 */
  error: unknown
  lastEventId: number | null
  atCapacity: boolean
  historyExhausted: boolean
  loadingOlder: boolean
}

const MAX_ID = 9007199254740991

/** gap 事件 data：`{stream, reason, from_id, through_id}`；不合契约返回 null */
export function parseGap(data: string): { fromId: number; throughId: number } | null {
  let value: Record<string, unknown>
  try {
    value = JSON.parse(data)
  } catch {
    return null
  }
  const { from_id: fromId, through_id: throughId } = value ?? {}
  const valid = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 1 && n <= MAX_ID
  if (!valid(fromId) || !valid(throughId) || fromId > throughId) return null
  return { fromId, throughId }
}

/** 按 id 合并去重并升序，超过 max 丢最旧的 */
export function mergeAscending<T extends TailEntry>(current: readonly T[], incoming: readonly T[], max: number): T[] {
  if (!incoming.length) return current.slice(-max)
  const byId = new Map<number, T>()
  for (const entry of current) byId.set(entry.id, entry)
  for (const entry of incoming) byId.set(entry.id, entry)
  return [...byId.values()].sort((a, b) => a.id - b.id).slice(-max)
}

export interface LogTailOptions {
  reconnectDelays?: number[]
  maxFailures?: number
  pollIntervalMs?: number
  maxEntries?: number
  pageSize?: number
}

export function createLogTail<T extends TailEntry>(deps: LogTailDeps<T>, options: LogTailOptions = {}) {
  const config = { ...LOG_TAIL_DEFAULTS, ...options }
  const setTimer = deps.setInterval ?? ((handler: () => void, ms: number) => setInterval(handler, ms))
  const clearTimer = deps.clearInterval ?? ((timer: unknown) => clearInterval(timer as ReturnType<typeof setInterval>))

  let mode: LogTailMode = 'idle'
  let entries: T[] = []
  let rejected = 0
  let lost = 0
  let reconnectAttempt = 0
  let error: unknown = null
  let lastEventId: number | null = null
  // 清屏后没有条目时，「加载更早」从这里往前翻
  let historyAnchor: number | null = null
  let historyExhausted = false
  let loadingOlder = false

  let stream: { close(): void } | null = null
  let pollTimer: unknown = null
  let pollAbort: AbortController | null = null
  let fetchAbort: AbortController | null = null
  /** 每次 start / resume / reconnect 递增；旧连接的迟到回调据此丢弃 */
  let generation = 0

  function snapshot(): LogTailSnapshot<T> {
    const delays = config.reconnectDelays
    return {
      mode,
      entries,
      rejected,
      lost,
      reconnectAttempt,
      nextDelayMs: mode === 'reconnecting' ? delays[Math.min(Math.max(reconnectAttempt, 1), delays.length) - 1] : null,
      error,
      lastEventId,
      atCapacity: entries.length >= config.maxEntries,
      historyExhausted,
      loadingOlder
    }
  }

  const notify = () => deps.onChange(snapshot())

  function accept(incoming: T[]) {
    if (!incoming.length) return
    entries = mergeAscending(entries, incoming, config.maxEntries)
    const newest = incoming.reduce((max, entry) => Math.max(max, entry.id), lastEventId ?? -1)
    lastEventId = newest >= 0 ? newest : lastEventId
  }

  function closeStream() {
    stream?.close()
    stream = null
  }

  function stopPolling() {
    if (pollTimer !== null) clearTimer(pollTimer)
    pollTimer = null
    pollAbort?.abort()
    pollAbort = null
  }

  function teardown() {
    generation++
    closeStream()
    stopPolling()
    fetchAbort?.abort()
    fetchAbort = null
    loadingOlder = false
  }

  function connect() {
    const gen = generation
    reconnectAttempt = 0
    mode = 'connecting'
    notify()
    stream = deps.openStream({
      lastEventId: lastEventId === null ? null : String(lastEventId),
      delays: config.reconnectDelays,
      maxRetries: config.maxFailures,
      onEvent: event => {
        if (gen !== generation) return
        if (event.event === 'gap') {
          const gap = parseGap(event.data)
          if (gap) {
            // 从区间中间续传时后端只发剩余部分，所以按区间长度计数不会重复
            lost += gap.throughId - gap.fromId + 1
            lastEventId = Math.max(lastEventId ?? 0, gap.throughId)
          } else {
            rejected++
          }
          notify()
          return
        }
        const entry = deps.parse(event.data)
        if (entry) accept([entry])
        else rejected++
        notify()
      },
      onStateChange: (state, cause) => {
        if (gen !== generation) return
        if (state === 'open') {
          mode = 'live'
          reconnectAttempt = 0
          error = null
        } else if (state === 'reconnecting') {
          mode = 'reconnecting'
          // sse.ts：流被服务端正常结束时也会进 reconnecting，但不带错误、不计入失败次数
          if (cause !== undefined) reconnectAttempt++
          error = cause ?? null
        } else if (state === 'failed') {
          mode = 'failed'
          error = cause ?? null
          stream = null
        } else {
          return
        }
        notify()
      },
      onDegrade: cause => {
        if (gen !== generation) return
        stream = null
        error = cause
        startPolling(gen)
      }
    })
  }

  async function pollOnce(gen: number) {
    pollAbort?.abort()
    const controller = new AbortController()
    pollAbort = controller
    try {
      const page = await deps.fetchPage({ beforeId: null, pageSize: config.pageSize, signal: controller.signal })
      if (gen !== generation) return
      const cursor = lastEventId
      accept(page.items.filter(entry => cursor === null || entry.id > cursor))
      error = null
    } catch (cause) {
      if (gen !== generation || controller.signal.aborted) return
      error = cause
    }
    notify()
  }

  function startPolling(gen: number) {
    mode = 'polling'
    reconnectAttempt = 0
    notify()
    void pollOnce(gen)
    pollTimer = setTimer(() => void pollOnce(gen), config.pollIntervalMs)
  }

  /** 初次加载（或筛选条件变化后重新加载）：清空内存，拉一页，再接实时流 */
  async function start() {
    teardown()
    const gen = generation
    entries = []
    rejected = 0
    lost = 0
    lastEventId = null
    historyAnchor = null
    historyExhausted = false
    error = null
    mode = 'loading'
    notify()
    const controller = new AbortController()
    fetchAbort = controller
    try {
      const page = await deps.fetchPage({ beforeId: null, pageSize: config.pageSize, signal: controller.signal })
      if (gen !== generation) return
      rejected = page.rejected
      accept(page.items)
      historyExhausted = page.items.length < config.pageSize
    } catch (cause) {
      if (gen !== generation || controller.signal.aborted) return
      error = cause
      mode = 'failed'
      notify()
      return
    }
    connect()
  }

  /** 页面隐藏：断开，保留游标 */
  function suspend() {
    if (mode === 'idle' || mode === 'stopped' || mode === 'paused' || mode === 'loading') return
    teardown()
    mode = 'paused'
    notify()
  }

  /** 页面回来，或用户点「重新连接」：从最后的 id 续上；从未加载成功过则重新开始 */
  function resume() {
    if (mode === 'live' || mode === 'connecting' || mode === 'reconnecting' || mode === 'loading') return
    if (lastEventId === null && !entries.length) {
      void start()
      return
    }
    teardown()
    error = null
    connect()
  }

  function stop() {
    teardown()
    mode = 'stopped'
    notify()
  }

  /** 清屏：只清内存，游标保留，实时流照常追加新条目 */
  function clear() {
    historyAnchor = lastEventId === null ? null : lastEventId + 1
    entries = []
    rejected = 0
    lost = 0
    historyExhausted = false
    notify()
  }

  async function loadOlder() {
    if (loadingOlder || historyExhausted || entries.length >= config.maxEntries) return
    const beforeId = entries.length ? entries[0].id : historyAnchor
    if (beforeId === null) return
    const gen = generation
    loadingOlder = true
    notify()
    const controller = new AbortController()
    try {
      const pageSize = Math.min(config.pageSize, config.maxEntries - entries.length)
      const page = await deps.fetchPage({ beforeId, pageSize, signal: controller.signal })
      if (gen !== generation) return
      rejected += page.rejected
      // 往前翻不推进游标，也不能挤掉最新的条目
      const byId = new Map<number, T>()
      for (const entry of [...page.items, ...entries]) byId.set(entry.id, entry)
      entries = [...byId.values()].sort((a, b) => a.id - b.id).slice(0, config.maxEntries)
      historyExhausted = page.items.length < pageSize
    } catch (cause) {
      if (gen !== generation) return
      error = cause
    } finally {
      if (gen === generation) {
        loadingOlder = false
        notify()
      }
    }
  }

  return {
    start,
    stop,
    suspend,
    resume,
    clear,
    loadOlder,
    get snapshot() {
      return snapshot()
    }
  }
}

export type LogTail<T extends TailEntry> = ReturnType<typeof createLogTail<T>>
