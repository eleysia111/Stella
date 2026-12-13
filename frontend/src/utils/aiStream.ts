/**
 * AI 候选的流式读取（返工文档 R11，契约 docs/ROLE-STUDIO-API-CONTRACT.md「AI 候选与流式输出」）。
 * 与 utils/sse.ts 的区别：这是一次性的 POST 流，不重连、不续传；用户随时可以中断。
 *
 * - 流开始前的错误是普通 JSON（如 503 NO_ACTIVE_PROVIDER）；流开始后的错误是 `event: error`，载荷是同一个错误包络
 * - `delta` 的文本是尚未校验的片段；只有 `done` 表示完整候选已通过后端校验
 * - 流结束却没有 done / error（连接断了）按 AI_STREAM_INTERRUPTED 报错，不把半截文本当成结果
 *
 * 抛出的错误与 axios 错误同形，requestFailure() 可以直接归一化。本文件不依赖 Vue / axios。
 */

import { createSseParser } from './sse'

export interface AiCandidate {
  candidate_text: string
  target_field: string
  source: string
  saved: boolean
  provider_id: string
  model: string
}

export interface AiStreamOptions {
  url: string
  headers?: Record<string, string>
  body: Record<string, unknown>
  signal?: AbortSignal
  onDelta: (text: string) => void
  fetchImpl?: typeof fetch
}

export interface AiStreamError extends Error {
  code?: string
  response?: { status: number | undefined; data: unknown }
}

function envelopeError(status: number | undefined, data: unknown): AiStreamError {
  return Object.assign(new Error('AI completion failed'), { response: { status, data } })
}

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

export async function streamAiCompletion(options: AiStreamOptions): Promise<AiCandidate> {
  const { url, headers = {}, body, signal, onDelta, fetchImpl = fetch } = options
  const response = await fetchImpl(url, {
    method: 'POST',
    headers: { ...headers, 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ ...body, stream: true }),
    signal
  })

  const type = response.headers.get('content-type') || ''
  if (!response.ok || !type.includes('text/event-stream') || !response.body) {
    let data: unknown = null
    try {
      data = await response.json()
    } catch {
      // 非 JSON 错误体不透出正文，只保留状态码
      data = null
    }
    throw envelopeError(response.status, data)
  }

  let done: AiCandidate | null = null
  let failure: AiStreamError | null = null
  const parser = createSseParser({
    onEvent(event) {
      if (done || failure) return
      const data = parseJson(event.data) as Record<string, unknown> | null
      if (event.event === 'delta') {
        if (data && typeof data.text === 'string') onDelta(data.text)
      } else if (event.event === 'done') {
        if (data && typeof data.candidate_text === 'string') done = data as unknown as AiCandidate
      } else if (event.event === 'error') {
        // 流内错误没有自己的 HTTP 状态（响应已经是 200），status 留空，文案按 error.code 取
        failure = envelopeError(undefined, data)
      }
    }
  })

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  try {
    for (;;) {
      const { value, done: finished } = await reader.read()
      if (finished) break
      parser.feed(decoder.decode(value, { stream: true }))
      if (done || failure) break
    }
    parser.end()
  } finally {
    // 提前结束（拿到终态或被中断）时关闭上游，后端据此停止生成
    reader.cancel().catch(() => undefined)
  }

  if (failure) throw failure
  if (!done) throw Object.assign(new Error('AI stream ended without a result'), { code: 'AI_STREAM_INTERRUPTED' })
  return done
}
