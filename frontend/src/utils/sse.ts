/**
 * fetch 版 SSE。不用 EventSource：它不能带 X-API-Key 头，也拿不到失败时的状态码与错误包络。
 *
 * 行为约定（对照 backend/app/api/v1/routes/diagnostics.py 的 /logs/stream）：
 * - 服务端每条事件带 `id:`；断线重连时以 `Last-Event-ID` 续传，不丢不重。
 * - 服务端空闲时每 15s 发一行注释心跳；超过 idleTimeoutMs 没有任何字节视为假死，主动断开重连。
 * - 401/403/404/422 不重试（重试也不会好），直接 failed；其余失败按指数退避重连。
 * - 连续失败 maxRetries 次后进入 degraded，由调用方改用轮询，不在这里静默吞掉。
 *
 * 本文件不依赖 Vue / axios / import.meta，契约测试可以直接在 vm 里加载。
 */

export interface SseEvent {
  id: string | null
  event: string
  data: string
}

export interface SseParser {
  feed(chunk: string): void
  /** 流结束时调用：按规范，末尾没有空行收尾的半条事件丢弃 */
  end(): void
}

/** 按 WHATWG 规范解析：\n、\r\n、\r 都算行尾；多行 data 以 \n 拼接；`:` 开头是注释。 */
export function createSseParser(handlers: {
  onEvent: (event: SseEvent) => void
  onComment?: (text: string) => void
  onRetry?: (ms: number) => void
}): SseParser {
  let buffer = ''
  let pendingCR = false
  let id: string | null = null
  let event = ''
  let data: string[] = []
  let hasData = false

  function dispatch() {
    if (hasData) handlers.onEvent({ id, event: event || 'message', data: data.join('\n') })
    event = ''
    data = []
    hasData = false
  }

  function line(text: string) {
    if (text === '') return dispatch()
    if (text.startsWith(':')) return handlers.onComment?.(text.slice(1).trimStart())
    const colon = text.indexOf(':')
    const field = colon < 0 ? text : text.slice(0, colon)
    let value = colon < 0 ? '' : text.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'data') {
      data.push(value)
      hasData = true
    } else if (field === 'event') {
      event = value
    } else if (field === 'id') {
      // 规范：含 NUL 的 id 忽略；id 在事件之间保留（作为 last event id）
      if (!value.includes('\0')) id = value
    } else if (field === 'retry') {
      if (/^\d+$/.test(value)) handlers.onRetry?.(Number(value))
    }
  }

  return {
    feed(chunk) {
      let text = chunk
      if (pendingCR && text.startsWith('\n')) text = text.slice(1)
      pendingCR = false
      buffer += text
      let start = 0
      for (let i = 0; i < buffer.length; i++) {
        const ch = buffer[i]
        if (ch === '\n' || ch === '\r') {
          line(buffer.slice(start, i))
          if (ch === '\r') {
            if (i + 1 === buffer.length) pendingCR = true
            else if (buffer[i + 1] === '\n') i++
          }
          start = i + 1
        }
      }
      buffer = buffer.slice(start)
    },
    end() {
      buffer = ''
      event = ''
      data = []
      hasData = false
    }
  }
}

export type SseState = 'connecting' | 'open' | 'reconnecting' | 'degraded' | 'failed' | 'closed'

/** 与 axios 错误同形，requestFailure() 可以直接归一化 */
export interface SseHttpError extends Error {
  response?: { status: number; data: unknown }
  code?: string
}

export interface EventStreamOptions {
  url: string
  headers?: Record<string, string>
  lastEventId?: string | null
  onEvent: (event: SseEvent) => void
  onStateChange?: (state: SseState, error?: unknown) => void
  /** 进入 degraded 时调用，参数为最后一次失败；调用方据此切到轮询 */
  onDegrade?: (error: unknown) => void
  maxRetries?: number
  baseDelayMs?: number
  maxDelayMs?: number
  /** 固定退避表（毫秒），第 n 次失败取第 n 项，超出取最后一项；给了就不用指数退避 */
  delays?: number[]
  idleTimeoutMs?: number
  /** 测试注入 */
  fetchImpl?: typeof fetch
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>
}

export interface EventStreamHandle {
  close(): void
  readonly state: SseState
  readonly lastEventId: string | null
  /** 当前循环结束（closed / failed / degraded）时 resolve，测试与清理用 */
  readonly done: Promise<void>
}

const NON_RETRYABLE = new Set([401, 403, 404, 405, 422])

function defaultSleep(ms: number, signal: AbortSignal) {
  return new Promise<void>(resolve => {
    if (signal.aborted) return resolve()
    const timer = setTimeout(resolve, ms)
    signal.addEventListener('abort', () => {
      clearTimeout(timer)
      resolve()
    }, { once: true })
  })
}

async function httpError(response: Response): Promise<SseHttpError> {
  let data: unknown = null
  try {
    data = await response.json()
  } catch {
    // 非 JSON 错误体（例如代理返回的 HTML）不透出正文，只保留状态码
    data = null
  }
  return Object.assign(new Error(`SSE request failed with status ${response.status}`), {
    response: { status: response.status, data }
  })
}

export function openEventStream(options: EventStreamOptions): EventStreamHandle {
  const {
    url,
    headers = {},
    onEvent,
    onStateChange,
    onDegrade,
    maxRetries = 5,
    baseDelayMs = 1000,
    maxDelayMs = 30000,
    idleTimeoutMs = 45000,
    delays,
    fetchImpl = fetch,
    sleep = defaultSleep
  } = options

  const lifetime = new AbortController()
  let state: SseState = 'connecting'
  let lastEventId = options.lastEventId ?? null
  let retryOverride: number | null = null

  function setState(next: SseState, error?: unknown) {
    if (state === next && next !== 'reconnecting') return
    state = next
    onStateChange?.(next, error)
  }

  /** 一次连接；正常读到流尾返回 undefined，失败抛出 */
  async function connectOnce(): Promise<void> {
    const attempt = new AbortController()
    const abortAttempt = () => attempt.abort()
    lifetime.signal.addEventListener('abort', abortAttempt, { once: true })
    let idleTimer: ReturnType<typeof setTimeout> | undefined
    let idleExpired = false
    const armIdle = () => {
      clearTimeout(idleTimer)
      idleTimer = setTimeout(() => {
        idleExpired = true
        attempt.abort()
      }, idleTimeoutMs)
    }

    try {
      const requestHeaders: Record<string, string> = { Accept: 'text/event-stream', ...headers }
      if (lastEventId) requestHeaders['Last-Event-ID'] = lastEventId
      armIdle()
      const response = await fetchImpl(url, { headers: requestHeaders, signal: attempt.signal, cache: 'no-store' })
      if (!response.ok) throw await httpError(response)
      const type = response.headers.get('content-type') ?? ''
      if (!type.includes('text/event-stream') || !response.body) {
        throw Object.assign(new Error(`SSE response has unexpected content-type "${type}"`), {
          code: 'SSE_BAD_CONTENT_TYPE'
        })
      }

      setState('open')
      const parser = createSseParser({
        onEvent: event => {
          if (event.id !== null) lastEventId = event.id
          onEvent(event)
        },
        onRetry: ms => {
          retryOverride = ms
        }
      })
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        armIdle()
        parser.feed(decoder.decode(value, { stream: true }))
      }
      parser.feed(decoder.decode())
      parser.end()
    } catch (error) {
      if (idleExpired && !lifetime.signal.aborted) {
        throw Object.assign(new Error(`SSE idle for ${idleTimeoutMs}ms, reconnecting`), { code: 'SSE_IDLE_TIMEOUT' })
      }
      throw error
    } finally {
      clearTimeout(idleTimer)
      lifetime.signal.removeEventListener('abort', abortAttempt)
    }
  }

  async function run() {
    let failures = 0
    while (!lifetime.signal.aborted) {
      try {
        await connectOnce()
        // 服务端正常结束流：重连续传，不计入失败
        failures = 0
      } catch (error) {
        if (lifetime.signal.aborted) break
        const status = (error as SseHttpError).response?.status
        if (status !== undefined && NON_RETRYABLE.has(status)) {
          setState('failed', error)
          return
        }
        failures++
        if (failures > maxRetries) {
          setState('degraded', error)
          onDegrade?.(error)
          return
        }
        setState('reconnecting', error)
        const backoff = retryOverride
          ?? (delays?.length ? delays[Math.min(failures, delays.length) - 1] : Math.min(maxDelayMs, baseDelayMs * 2 ** (failures - 1)))
        await sleep(backoff, lifetime.signal)
        continue
      }
      if (lifetime.signal.aborted) break
      setState('reconnecting')
      await sleep(retryOverride ?? baseDelayMs, lifetime.signal)
    }
    setState('closed')
  }

  onStateChange?.('connecting')
  const done = run()

  return {
    close() {
      lifetime.abort()
    },
    get state() {
      return state
    },
    get lastEventId() {
      return lastEventId
    },
    done
  }
}
