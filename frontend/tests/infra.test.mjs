/**
 * F4 基础设施单测：错误码映射、SSE 解析 / 续传 / 重连 / 降级、任务轮询、下载文件名；
 * F8 日志跟随（utils/logTail.ts）：固定退避、降级轮询、可见性、内存上限。
 * 与 api-contract.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑，不引入测试依赖。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const srcRoot = new URL('../src/', import.meta.url)

async function load(path, deps = {}) {
  const source = await readFile(new URL(path, srcRoot), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }
  })
  const module = { exports: {} }
  vm.runInNewContext(outputText, {
    module,
    exports: module.exports,
    require: specifier => {
      if (deps[specifier]) return deps[specifier]
      throw new Error(`unexpected require ${specifier}`)
    },
    Promise, Error, Object, Array, String, Number, Boolean, JSON, Math, Date, Map, Set, RegExp,
    setTimeout, clearTimeout, AbortController, TextDecoder, URL, decodeURIComponent, encodeURIComponent
  }, { filename: path })
  return module.exports
}

const errors = await load('api/errors.ts')
const response = await load('api/response.ts', { './errors': errors })
const sse = await load('utils/sse.ts')
const jobs = await load('utils/jobs.ts')
const blob = await load('utils/blob.ts')
const logTail = await load('utils/logTail.ts')

const axiosFailure = (status, code, extra = {}) =>
  Object.assign(new Error(code), {
    response: { status, data: { success: false, error: { code, message: 'server text', ...extra }, meta: { request_id: 'req-9' } } }
  })

// ---------------------------------------------------------------- 错误层

test('错误文案按 error.code 选择，同一状态码的不同 code 给出不同说明', () => {
  const unauthorized = response.requestFailure(axiosFailure(502, 'UPSTREAM_UNAUTHORIZED'))
  const notFound = response.requestFailure(axiosFailure(502, 'UPSTREAM_NOT_FOUND'))
  assert.match(unauthorized.message, /密钥/)
  assert.match(notFound.message, /地址/)
  assert.ok(unauthorized.hint, '登记了处理建议的 code 要带 hint')
  assert.equal(unauthorized.requestId, 'req-9')
})

test('后端 message 不直接展示；未登记 code 落回状态码文案；没有状态码视为网络失败', () => {
  const unknown = response.requestFailure(axiosFailure(409, 'SOMETHING_NEW'))
  assert.equal(unknown.code, 'SOMETHING_NEW')
  assert.equal(unknown.message, errors.STATUS_COPY[409])
  assert.doesNotMatch(unknown.message, /server text/)
  const network = response.requestFailure(Object.assign(new Error('x'), { code: 'ERR_NETWORK' }))
  assert.equal(network.status, null)
  assert.equal(network.message, errors.NETWORK_COPY)
  const generic = response.requestFailure(axiosFailure(418, 'HTTP_ERROR'))
  assert.equal(generic.message, errors.FALLBACK_COPY)
})

test('details 只在是对象时透出', () => {
  const withDetails = response.requestFailure(axiosFailure(502, 'UPSTREAM_TIMEOUT', { details: { latency_ms: 30000 } }))
  assert.equal(withDetails.details.latency_ms, 30000)
  const scalar = response.requestFailure(axiosFailure(502, 'UPSTREAM_TIMEOUT', { details: 'raw upstream body' }))
  assert.equal('details' in scalar, false)
})

// ---------------------------------------------------------------- SSE 解析

function collect(chunks) {
  const events = []
  const comments = []
  const retries = []
  const parser = sse.createSseParser({
    onEvent: e => events.push({ ...e }),
    onComment: c => comments.push(c),
    onRetry: ms => retries.push(ms)
  })
  for (const chunk of chunks) parser.feed(chunk)
  parser.end()
  return { events, comments, retries }
}

test('SSE 解析：跨块切分、CRLF / CR 行尾、多行 data、注释与 retry', () => {
  const { events, comments, retries } = collect([
    'id: 1\nevent: log\nda',
    'ta: {"a":1}\n\n: heartbeat\n\n',
    'id: 2\r',
    '\nevent: log\r\ndata: line1\rdata: line2\r\n\r\n',
    'retry: 2500\n\ndata: no-id\n\n'
  ])
  assert.deepEqual(events, [
    { id: '1', event: 'log', data: '{"a":1}' },
    { id: '2', event: 'log', data: 'line1\nline2' },
    { id: '2', event: 'message', data: 'no-id' }
  ])
  assert.deepEqual(comments, ['heartbeat'])
  assert.deepEqual(retries, [2500])
})

test('SSE 解析：没有空行收尾的半条事件丢弃；只有 event 没有 data 不派发', () => {
  const { events } = collect(['event: log\n\n', 'data: tail-without-blank-line'])
  assert.deepEqual(events, [])
})

// ---------------------------------------------------------------- SSE 连接

function streamResponse(chunks, { status = 200, type = 'text/event-stream' } = {}) {
  const encoder = new TextEncoder()
  const body = new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    }
  })
  return new Response(body, { status, headers: { 'content-type': type } })
}

const jsonResponse = (status, code) =>
  new Response(JSON.stringify({ success: false, error: { code, message: code }, meta: { request_id: 'req-sse' } }), {
    status,
    headers: { 'content-type': 'application/json' }
  })

const instantSleep = () => Promise.resolve()

test('SSE 断线后带 Last-Event-ID 续传，事件不丢不重', async () => {
  const calls = []
  const plan = [
    () => streamResponse(['id: 1\nevent: log\ndata: a\n\n', 'id: 2\nevent: log\ndata: b\n\n']),
    () => streamResponse(['id: 3\nevent: log\ndata: c\n\n'])
  ]
  const received = []
  const handle = sse.openEventStream({
    url: '/api/v1/diagnostics/logs/stream',
    headers: { 'X-API-Key': 'k' },
    fetchImpl: async (_url, init) => {
      calls.push(init.headers)
      const next = plan.shift()
      if (!next) {
        handle.close()
        throw Object.assign(new Error('aborted'), { name: 'AbortError' })
      }
      return next()
    },
    sleep: instantSleep,
    onEvent: e => received.push(e.data)
  })
  await handle.done
  assert.deepEqual(received, ['a', 'b', 'c'])
  assert.equal(calls[0]['Last-Event-ID'], undefined)
  assert.equal(calls[1]['Last-Event-ID'], '2')
  assert.equal(calls[2]['Last-Event-ID'], '3')
  assert.equal(calls[0]['X-API-Key'], 'k')
  assert.equal(handle.state, 'closed')
})

test('SSE 401 / 422 不重试，直接 failed，错误可被 requestFailure 归一化', async () => {
  let attempts = 0
  let lastError
  const handle = sse.openEventStream({
    url: '/x',
    fetchImpl: async () => {
      attempts++
      return jsonResponse(401, 'UNAUTHORIZED')
    },
    sleep: instantSleep,
    onEvent: () => {},
    onStateChange: (state, error) => {
      if (error) lastError = error
    }
  })
  await handle.done
  assert.equal(attempts, 1)
  assert.equal(handle.state, 'failed')
  const failure = response.requestFailure(lastError)
  assert.equal(failure.status, 401)
  assert.equal(failure.code, 'UNAUTHORIZED')
  assert.equal(failure.requestId, 'req-sse')
})

test('SSE 连续失败超过上限后降级，退避时长指数增长且有上限', async () => {
  const delays = []
  let degradedWith
  const handle = sse.openEventStream({
    url: '/x',
    maxRetries: 4,
    baseDelayMs: 1000,
    maxDelayMs: 5000,
    fetchImpl: async () => jsonResponse(503, 'SERVICE_UNAVAILABLE'),
    sleep: async ms => {
      delays.push(ms)
    },
    onEvent: () => {},
    onDegrade: error => {
      degradedWith = error
    }
  })
  await handle.done
  assert.deepEqual(delays, [1000, 2000, 4000, 5000])
  assert.equal(handle.state, 'degraded')
  assert.equal(response.requestFailure(degradedWith).code, 'SERVICE_UNAVAILABLE')
})

test('SSE 返回非 event-stream（例如代理给了 HTML）按可重试失败处理', async () => {
  let attempts = 0
  const handle = sse.openEventStream({
    url: '/x',
    maxRetries: 1,
    fetchImpl: async () => {
      attempts++
      return streamResponse(['<html>'], { type: 'text/html' })
    },
    sleep: instantSleep,
    onEvent: () => {}
  })
  await handle.done
  assert.equal(attempts, 2)
  assert.equal(handle.state, 'degraded')
})

test('SSE 空闲超时后主动断开重连', async () => {
  let attempts = 0
  const errorsSeen = []
  const handle = sse.openEventStream({
    url: '/x',
    idleTimeoutMs: 20,
    maxRetries: 1,
    fetchImpl: async (_url, init) => {
      attempts++
      // 永不发数据的流，只在 abort 时报错
      const body = new ReadableStream({
        start(controller) {
          init.signal.addEventListener('abort', () => controller.error(Object.assign(new Error('aborted'), { name: 'AbortError' })))
        }
      })
      return new Response(body, { headers: { 'content-type': 'text/event-stream' } })
    },
    sleep: instantSleep,
    onEvent: () => {},
    onStateChange: (_state, error) => {
      if (error) errorsSeen.push(error.code)
    }
  })
  await handle.done
  assert.equal(attempts, 2)
  assert.deepEqual(errorsSeen, ['SSE_IDLE_TIMEOUT', 'SSE_IDLE_TIMEOUT'])
  assert.equal(handle.state, 'degraded')
})

test('SSE close() 立即结束，不再重连', async () => {
  let attempts = 0
  const handle = sse.openEventStream({
    url: '/x',
    fetchImpl: async (_url, init) => {
      attempts++
      const body = new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('id: 1\ndata: a\n\n'))
          init.signal.addEventListener('abort', () => controller.error(Object.assign(new Error('aborted'), { name: 'AbortError' })))
        }
      })
      return new Response(body, { headers: { 'content-type': 'text/event-stream' } })
    },
    sleep: instantSleep,
    onEvent: () => handle.close()
  })
  await handle.done
  assert.equal(attempts, 1)
  assert.equal(handle.state, 'closed')
  assert.equal(handle.lastEventId, '1')
})

// ---------------------------------------------------------------- 任务轮询

test('任务轮询：只在阶段变化时通知，failed 原样返回不抛', async () => {
  const states = [
    { status: 'pending' },
    { status: 'running', stage: 'stop', stage_label: '停止后台任务' },
    { status: 'running', stage: 'stop', stage_label: '停止后台任务' },
    { status: 'failed', stage: 'load', stage_label: '加载角色', error: { code: 'ROLE_NOT_FOUND' }, rolled_back: true }
  ]
  const progress = []
  const result = await jobs.pollJob(async () => states.shift(), { sleep: instantSleep, onProgress: s => progress.push(s.status + ':' + (s.stage ?? '')) })
  assert.equal(result.status, 'failed')
  assert.equal(result.rolled_back, true)
  assert.deepEqual(progress, ['pending:', 'running:stop', 'failed:load'])
})

test('任务轮询：单次失败退避重试，连续失败达到上限才抛出', async () => {
  const delays = []
  let calls = 0
  const flaky = async () => {
    calls++
    if (calls <= 2) throw new Error(`blip ${calls}`)
    return { status: 'succeeded' }
  }
  const result = await jobs.pollJob(flaky, { intervalMs: 500, maxIntervalMs: 1500, sleep: async ms => { delays.push(ms) } })
  assert.equal(result.status, 'succeeded')
  assert.deepEqual(delays, [1000, 1500])

  await assert.rejects(
    jobs.pollJob(async () => { throw new Error('down') }, { maxConsecutiveErrors: 3, sleep: instantSleep }),
    /down/
  )
})

test('任务轮询：超时抛 JOB_POLL_TIMEOUT 并带上最后状态；中断抛 JOB_POLL_ABORTED', async () => {
  let clock = 0
  const timeout = await jobs
    .pollJob(async () => ({ status: 'running', stage: 'load' }), {
      timeoutMs: 3000,
      intervalMs: 1000,
      now: () => clock,
      sleep: async ms => { clock += ms }
    })
    .catch(e => e)
  assert.equal(timeout.code, 'JOB_POLL_TIMEOUT')
  assert.equal(timeout.lastState.stage, 'load')

  const controller = new AbortController()
  controller.abort()
  const aborted = await jobs.pollJob(async () => ({ status: 'running' }), { signal: controller.signal }).catch(e => e)
  assert.equal(aborted.code, 'JOB_POLL_ABORTED')
})

// ---------------------------------------------------------------- Blob

test('下载文件名：filename* 优先，去掉路径与控制字符', () => {
  const pick = blob.filenameFromDisposition
  assert.equal(pick(`attachment; filename="a.json"; filename*=UTF-8''%E8%AF%8A%E6%96%AD.json`), '诊断.json')
  assert.equal(pick('attachment; filename="stella-logs.json"'), 'stella-logs.json')
  assert.equal(pick('attachment; filename=plain.txt'), 'plain.txt')
  assert.equal(pick('attachment; filename="../../etc/passwd"'), '.._.._etc_passwd')
  assert.equal(pick('attachment; filename=".."'), null)
  assert.equal(pick('inline'), null)
  assert.equal(pick(null), null)
})

test('fetchBlob 失败时抛出可归一化的错误，不透出非 JSON 正文', async () => {
  const error = await blob
    .fetchBlob('/api/v1/roles/x/assets/avatar', { fetchImpl: async () => jsonResponse(404, 'ROLE_NOT_FOUND') })
    .catch(e => e)
  const failure = response.requestFailure(error)
  assert.equal(failure.code, 'ROLE_NOT_FOUND')
  assert.equal(failure.status, 404)

  const html = await blob
    .fetchBlob('/x', { fetchImpl: async () => new Response('<html>secret</html>', { status: 500 }) })
    .catch(e => e)
  assert.equal(html.response.data, null)
  assert.equal(response.requestFailure(html).message, errors.STATUS_COPY[500])
})

test('fetchBlob 成功时带回 ETag 与文件名', async () => {
  const result = await blob.fetchBlob('/x', {
    headers: { 'X-API-Key': 'k' },
    fetchImpl: async (_url, init) => {
      assert.equal(init.headers['X-API-Key'], 'k')
      return new Response('{}', {
        headers: { etag: '"v2"', 'content-disposition': 'attachment; filename="logs.json"', 'last-modified': 'Sat, 07 Nov 2026 04:00:00 GMT' }
      })
    }
  })
  assert.equal(result.etag, '"v2"')
  assert.equal(result.filename, 'logs.json')
  assert.equal(await result.blob.text(), '{}')
})

// ---------------------------------------------------------------- 日志跟随（F8）

/** vm 里建的数组与本 realm 的不是同一个 Array，deepEqual 前先拷成普通值 */
const plain = value => JSON.parse(JSON.stringify(value))

test('SSE 固定退避表：1 → 2 → 5 秒，3 次重连都失败后降级', async () => {
  const delays = []
  let attempts = 0
  const handle = sse.openEventStream({
    url: '/x',
    maxRetries: 3,
    delays: [1000, 2000, 5000],
    fetchImpl: async () => {
      attempts++
      return jsonResponse(503, 'CORE_UNAVAILABLE')
    },
    sleep: async ms => {
      delays.push(ms)
    },
    onEvent: () => {}
  })
  await handle.done
  assert.deepEqual(delays, [1000, 2000, 5000])
  assert.equal(attempts, 4, '首连 + 3 次重连')
  assert.equal(handle.state, 'degraded')
})

/** 手动驱动的假流与假定时器：测试里按步骤触发事件、断线、降级 */
function tailHarness({ pages = [] } = {}) {
  const streams = []
  const fetches = []
  const timers = new Map()
  let timerSeq = 0
  const snapshots = []
  const tail = logTail.createLogTail({
    openStream: handlers => {
      const stream = { handlers, closed: false, close() { this.closed = true } }
      streams.push(stream)
      return stream
    },
    fetchPage: async options => {
      fetches.push({ beforeId: options.beforeId, pageSize: options.pageSize })
      const next = pages.length ? pages.shift() : { items: [], rejected: 0 }
      if (next instanceof Error) throw next
      return typeof next === 'function' ? next(options) : next
    },
    parse: data => {
      const value = JSON.parse(data)
      return typeof value.id === 'number' ? value : null
    },
    onChange: snapshot => snapshots.push(snapshot),
    setInterval: handler => {
      timers.set(++timerSeq, handler)
      return timerSeq
    },
    clearInterval: id => timers.delete(id)
  })
  const flush = () => new Promise(resolve => setTimeout(resolve, 0))
  return { tail, streams, fetches, timers, snapshots, flush }
}

const desc = (from, to) => Array.from({ length: from - to + 1 }, (_, i) => ({ id: from - i }))
const event = id => ({ id: String(id), event: 'log', data: JSON.stringify({ id }) })

test('日志跟随：先拉一页再以最大 id 续传；SSE 事件按 id 升序合并去重', async () => {
  const { tail, streams, flush } = tailHarness({ pages: [{ items: desc(12, 10), rejected: 1 }] })
  await tail.start()
  assert.equal(streams.length, 1)
  assert.equal(streams[0].handlers.lastEventId, '12')
  assert.deepEqual(plain(streams[0].handlers.delays), [1000, 2000, 5000])
  assert.equal(streams[0].handlers.maxRetries, 3)
  streams[0].handlers.onStateChange('open')
  streams[0].handlers.onEvent(event(13))
  streams[0].handlers.onEvent(event(12))
  streams[0].handlers.onEvent({ id: '14', event: 'log', data: '{"bad":true}' })
  await flush()
  const snap = tail.snapshot
  assert.equal(snap.mode, 'live')
  assert.deepEqual(plain(snap.entries.map(e => e.id)), [10, 11, 12, 13])
  assert.equal(snap.lastEventId, 13)
  assert.equal(snap.rejected, 2, '首页 1 条 + 流里 1 条不合契约')
})

test('日志跟随：gap 事件计入 lost 并推进游标，不当作日志、不算格式错误；坏的 gap 才算不合契约', async () => {
  const { tail, streams, flush } = tailHarness({ pages: [{ items: desc(12, 10), rejected: 0 }] })
  await tail.start()
  const stream = streams[0].handlers
  stream.onStateChange('open')
  stream.onEvent({ id: '15', event: 'gap', data: JSON.stringify({ stream: 'runtime', reason: 'runtime_restart', from_id: 13, through_id: 15 }) })
  stream.onEvent(event(16))
  stream.onEvent({ id: '17', event: 'gap', data: JSON.stringify({ stream: 'runtime', reason: 'buffer_overrun', from_id: 18, through_id: 17 }) })
  await flush()
  const snap = tail.snapshot
  assert.deepEqual(plain(snap.entries.map(e => e.id)), [10, 11, 12, 16])
  assert.equal(snap.lost, 3, 'id 13–15 不可用')
  assert.equal(snap.rejected, 1, '区间颠倒的 gap 不合契约')
  assert.equal(snap.lastEventId, 16)

  // 断线后从 gap 推进后的游标续传，不会再要一次已经报告过的缺口
  const { tail: tail2, streams: streams2, flush: flush2 } = tailHarness({ pages: [{ items: desc(12, 10), rejected: 0 }] })
  await tail2.start()
  streams2[0].handlers.onStateChange('open')
  streams2[0].handlers.onEvent({ id: '20', event: 'gap', data: JSON.stringify({ stream: 'runtime', reason: 'buffer_overrun', from_id: 13, through_id: 20 }) })
  await flush2()
  tail2.suspend()
  tail2.resume()
  assert.equal(streams2[1].handlers.lastEventId, '20')

  tail2.clear()
  assert.equal(tail2.snapshot.lost, 0, '清屏同时清掉提示')
})

test('日志跟随：重连计数与下一次等待时长；降级后每 5 秒轮询，只合并比游标新的条目', async () => {
  const { tail, streams, timers, fetches, flush } = tailHarness({
    pages: [{ items: desc(5, 1), rejected: 0 }, { items: desc(7, 3), rejected: 0 }, new Error('offline')]
  })
  await tail.start()
  const stream = streams[0].handlers
  // 服务端正常结束流：续连，不算失败
  stream.onStateChange('reconnecting')
  assert.equal(tail.snapshot.reconnectAttempt, 0)
  assert.equal(tail.snapshot.nextDelayMs, 1000)
  stream.onStateChange('reconnecting', new Error('a'))
  assert.equal(tail.snapshot.reconnectAttempt, 1)
  assert.equal(tail.snapshot.nextDelayMs, 1000)
  stream.onStateChange('reconnecting', new Error('b'))
  stream.onStateChange('reconnecting', new Error('c'))
  assert.equal(tail.snapshot.nextDelayMs, 5000)
  stream.onDegrade(new Error('d'))
  await flush()
  assert.equal(tail.snapshot.mode, 'polling')
  assert.equal(timers.size, 1)
  assert.deepEqual(fetches.at(-1), { beforeId: null, pageSize: 100 })
  assert.deepEqual(plain(tail.snapshot.entries.map(e => e.id)), [1, 2, 3, 4, 5, 6, 7])
  assert.equal(tail.snapshot.lastEventId, 7)
  // 轮询失败：保留已有条目，记录错误，继续轮询
  ;[...timers.values()][0]()
  await flush()
  assert.equal(tail.snapshot.mode, 'polling')
  assert.ok(tail.snapshot.error)
  assert.equal(tail.snapshot.entries.length, 7)
})

test('日志跟随：页面隐藏时断开并停止轮询，回来时从最后的 id 重新连接实时流', async () => {
  const { tail, streams, timers, flush } = tailHarness({ pages: [{ items: desc(3, 1), rejected: 0 }, { items: [], rejected: 0 }] })
  await tail.start()
  streams[0].handlers.onDegrade(new Error('x'))
  await flush()
  assert.equal(timers.size, 1)
  tail.suspend()
  assert.equal(tail.snapshot.mode, 'paused')
  assert.equal(timers.size, 0)
  tail.resume()
  assert.equal(streams.length, 2)
  assert.equal(streams[1].handlers.lastEventId, '3')
  // 旧连接的迟到回调被丢弃
  streams[0].handlers.onEvent(event(99))
  assert.equal(tail.snapshot.entries.some(e => e.id === 99), false)
  streams[1].handlers.onStateChange('open')
  assert.equal(tail.snapshot.mode, 'live')
})

test('日志跟随：内存最多 500 条丢最旧；往前翻用 before_id，到上限不再加载；401 进入 failed', async () => {
  const { tail, streams, fetches } = tailHarness({
    pages: [
      { items: desc(1000, 901), rejected: 0 },
      options => ({ items: desc(options.beforeId - 1, options.beforeId - options.pageSize), rejected: 0 })
    ]
  })
  await tail.start()
  await tail.loadOlder()
  assert.deepEqual(fetches.at(-1), { beforeId: 901, pageSize: 100 })
  assert.equal(tail.snapshot.entries[0].id, 801)
  for (let id = 1001; id <= 1400; id++) streams[0].handlers.onEvent(event(id))
  const snap = tail.snapshot
  assert.equal(snap.entries.length, 500)
  assert.equal(snap.entries[0].id, 901)
  assert.equal(snap.entries.at(-1).id, 1400)
  assert.equal(snap.atCapacity, true)
  const before = fetches.length
  await tail.loadOlder()
  assert.equal(fetches.length, before, '到上限不再请求')

  streams[0].handlers.onStateChange('failed', Object.assign(new Error('401'), { response: { status: 401 } }))
  assert.equal(tail.snapshot.mode, 'failed')
})

test('日志跟随：清屏只清内存，往前翻从清屏时的游标开始；初次加载失败进入 failed，resume 重新开始', async () => {
  const { tail, fetches } = tailHarness({
    pages: [{ items: desc(20, 11), rejected: 0 }, { items: desc(20, 11), rejected: 0 }, new Error('down'), { items: desc(2, 1), rejected: 0 }]
  })
  await tail.start()
  tail.clear()
  assert.equal(tail.snapshot.entries.length, 0)
  assert.equal(tail.snapshot.lastEventId, 20)
  await tail.loadOlder()
  assert.equal(fetches.at(-1).beforeId, 21)

  await tail.start()
  assert.equal(tail.snapshot.mode, 'failed')
  tail.resume()
  await new Promise(resolve => setTimeout(resolve, 0))
  assert.deepEqual(plain(tail.snapshot.entries.map(e => e.id)), [1, 2])
})

// ---------------------------------------------------------------- AI 候选流（R11）

async function loadAiStream() {
  const sse = await load('utils/sse.ts')
  return load('utils/aiStream.ts', { './sse': sse })
}

const sseBlock = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
const AI_DONE = { candidate_text: 'rules: 自然简短', target_field: 'speaking_style', source: 'llm', saved: false, provider_id: 'p1', model: 'm1' }

test('AI 流：POST 带 stream:true；delta 逐片回调（片段可跨传输块）；返回值是 done 的完整候选', async () => {
  const { streamAiCompletion } = await loadAiStream()
  const calls = []
  const deltas = []
  const blocks = sseBlock('delta', { text: 'rules: ' }) + sseBlock('delta', { text: '自然简短' }) + sseBlock('done', AI_DONE)
  const result = await streamAiCompletion({
    url: '/api/v1/roles/studio/ai-complete',
    headers: { 'X-API-Key': 'k' },
    body: { role_name: '星见', target_field: 'speaking_style' },
    onDelta: text => deltas.push(text),
    // 故意从事件中间切开，验证解析不依赖传输块边界
    fetchImpl: async (url, init) => {
      calls.push({ url, init })
      return streamResponse([blocks.slice(0, 20), blocks.slice(20, 61), blocks.slice(61)])
    }
  })
  assert.equal(calls[0].init.method, 'POST')
  assert.equal(JSON.parse(calls[0].init.body).stream, true)
  assert.equal(calls[0].init.headers['X-API-Key'], 'k')
  assert.deepEqual(deltas, ['rules: ', '自然简短'])
  assert.deepEqual(plain(result), AI_DONE)
})

test('AI 流：流内 error 事件抛出同一错误包络（带校验 issues），不会把已收到的片段当结果', async () => {
  const { streamAiCompletion } = await loadAiStream()
  const envelope = {
    success: false,
    error: { code: 'AI_OUTPUT_INVALID', message: 'x', details: { issues: [{ file: 'persona/rules.yaml', line: 2, column: 1, severity: 'error', code: 'SPEAKING_STYLE_YAML_INVALID', message: 'm' }] } },
    meta: { request_id: 'req-ai' }
  }
  const error = await streamAiCompletion({
    url: '/x', body: {}, onDelta() {},
    fetchImpl: async () => streamResponse([sseBlock('delta', { text: 'rules' }), sseBlock('error', envelope)])
  }).catch(e => e)
  assert.equal(error.response.data.error.code, 'AI_OUTPUT_INVALID')
  assert.equal(error.response.data.error.details.issues[0].line, 2)
  assert.equal(error.response.status, undefined)
})

test('AI 流：开始前的错误是普通 JSON（带状态码）；断流没有终态时报 AI_STREAM_INTERRUPTED', async () => {
  const { streamAiCompletion } = await loadAiStream()
  const early = await streamAiCompletion({
    url: '/x', body: {}, onDelta() {}, fetchImpl: async () => jsonResponse(503, 'NO_ACTIVE_PROVIDER')
  }).catch(e => e)
  assert.equal(early.response.status, 503)
  assert.equal(early.response.data.error.code, 'NO_ACTIVE_PROVIDER')

  const cut = await streamAiCompletion({
    url: '/x', body: {}, onDelta() {}, fetchImpl: async () => streamResponse([sseBlock('delta', { text: '半截' })])
  }).catch(e => e)
  assert.equal(cut.code, 'AI_STREAM_INTERRUPTED')
})
