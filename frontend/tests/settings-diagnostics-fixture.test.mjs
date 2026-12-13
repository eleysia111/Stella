/**
 * 设置与诊断（F8）用到的 fixture 端点按返工文档目标契约返回（R6 / N6 / 前端 F8 补充）。
 * 锁住形状，并验证日志流的续传、断线与降级开关本身是可靠的——前端的重连实测依赖它们。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))

async function startFixture(t, env = {}) {
  const child = spawn(process.execPath, [fixturePath], {
    env: { ...process.env, FIXTURE_PORT: '0', ...env },
    stdio: ['ignore', 'pipe', 'pipe']
  })
  let stdout = ''
  let stderr = ''
  child.stdout.setEncoding('utf8')
  child.stderr.setEncoding('utf8')
  child.stdout.on('data', chunk => { stdout += chunk })
  child.stderr.on('data', chunk => { stderr += chunk })

  t.after(async () => {
    if (child.exitCode !== null || child.signalCode !== null) return
    const exited = once(child, 'exit')
    child.kill()
    await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 1000))])
  })

  let timer
  const port = await Promise.race([
    new Promise((resolve, reject) => {
      child.stdout.on('data', () => {
        const match = stdout.match(/synthetic API on http:\/\/127\.0\.0\.1:(\d+)/)
        if (match) resolve(Number(match[1]))
      })
      child.once('exit', code => reject(new Error(`fixture exited before startup (${code}): ${stderr}`)))
    }),
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`fixture startup timed out: ${stderr}`)), 5000)
    })
  ])
  clearTimeout(timer)

  const base = `http://127.0.0.1:${port}`
  const call = async (path, method = 'GET', body) => {
    const response = await fetch(`${base}${path}`, {
      method,
      headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body)
    })
    return { status: response.status, headers: response.headers, body: await response.json() }
  }
  return { call, base }
}

/** 读 SSE 直到拿到 count 个事件或超时；返回事件与 id */
async function readEvents(base, path, { headers = {}, count, timeoutMs = 3000 } = {}) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  const response = await fetch(`${base}${path}`, { headers: { Accept: 'text/event-stream', ...headers }, signal: controller.signal })
  if (!response.ok) {
    clearTimeout(timer)
    return { status: response.status, body: await response.json(), events: [] }
  }
  const events = []
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (events.length < count) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let index
      while ((index = buffer.indexOf('\n\n')) >= 0) {
        const block = buffer.slice(0, index)
        buffer = buffer.slice(index + 2)
        const id = block.match(/^id: (.+)$/m)?.[1]
        const data = block.match(/^data: (.+)$/m)?.[1]
        if (data) events.push({ id: Number(id), data: JSON.parse(data) })
      }
    }
  } catch (error) {
    if (error.name !== 'AbortError') throw error
  } finally {
    clearTimeout(timer)
    controller.abort()
  }
  return { status: response.status, contentType: response.headers.get('content-type'), events }
}

const OFFSET = /[+-]\d{2}:\d{2}$/
const ADVANCED_KEYS = ['autoBackup', 'cacheTTL', 'enableCache', 'enableMetrics', 'logLevel']

test('设置按 R6：高级设置逐项 {applied, requires_restart, supported}；改了要重启的项进入 pending_restart', async t => {
  const { call } = await startFixture(t)
  const settings = (await call('/v1/settings')).body.data
  assert.equal(settings.api.apiKey, '')
  assert.equal(settings.api.apiKeyConfigured, true)
  assert.deepEqual(Object.keys(settings.advanced_status).sort(), ADVANCED_KEYS)
  for (const item of Object.values(settings.advanced_status)) {
    assert.deepEqual(Object.keys(item).sort(), ['applied', 'requires_restart', 'supported'])
  }
  assert.equal(settings.advanced_status.enableCache.supported, false)
  assert.equal(settings.advanced_status.logLevel.applied, true)
  // 供应商部分仍由 F6 / F7 区块提供
  assert.ok(Array.isArray(settings.providers))

  const saved = await call('/v1/settings', 'POST', { advanced: { logLevel: 'debug', autoBackup: false } })
  assert.equal(saved.status, 200)
  assert.equal(saved.body.data.advanced.logLevel, 'debug')
  assert.equal(saved.body.data.requires_restart, true)
  assert.equal(saved.body.data.applied, false)
  assert.deepEqual(saved.body.data.advanced_status.autoBackup, { applied: false, requires_restart: true, supported: true })
  assert.deepEqual(saved.body.data.advanced_status.logLevel, { applied: true, requires_restart: false, supported: true })
  const pending = (await call('/v1/system/state')).body.data.pending_restart
  assert.equal(pending.filter(item => item.kind === 'settings').length, 1)
  assert.match(pending.find(item => item.kind === 'settings').since, OFFSET)

  const invalid = await call('/v1/settings', 'POST', { advanced: { cacheTTL: -1 } })
  assert.equal(invalid.status, 422)
  assert.equal(invalid.body.error.code, 'INVALID_INPUT')
  assert.equal(invalid.body.error.details.field, 'advanced.cacheTTL')
  // 密钥由宿主管理，写入非空值必须被拒绝
  const key = await call('/v1/settings/api', 'POST', { apiKey: 'sk-should-not-save' })
  assert.equal(key.status, 422)
  assert.equal(key.body.error.details.field, 'api.apiKey')
  const api = await call('/v1/settings/api', 'POST', { timeout: 15000, retryAttempts: 1 })
  assert.equal(api.body.data.timeout, 15000)
  assert.equal(typeof api.body.data.applied, 'boolean')

  await call('/__fixture__/diagnostics?settings=legacy&api_key=missing')
  const legacy = (await call('/v1/settings')).body.data
  assert.equal('advanced_status' in legacy, false)
  assert.equal(legacy.api.apiKeyConfigured, false)
})

test('关于与自检：system-info 带版本与数据库路径；自检逐项 {key, label, status, message, suggestion} 且 local_only', async t => {
  const { call } = await startFixture(t)
  const info = (await call('/v1/status/system-info')).body.data
  for (const field of ['apiVersion', 'coreVersion', 'databasePath']) assert.equal(typeof info[field], 'string')

  const run = (await call('/v1/diagnostics/run', 'POST', {})).body.data
  assert.equal(run.local_only, true)
  assert.match(run.ran_at, OFFSET)
  // G4 契约只有这两项（docs/F13-API-GAPS-CONTRACT.md）；warn / error 的解析由 api-contract 测试覆盖
  assert.deepEqual(run.checks.map(check => check.key), ['database', 'runtime'])
  for (const check of run.checks) {
    assert.deepEqual(Object.keys(check).sort(), ['key', 'label', 'message', 'status', 'suggestion'])
    assert.ok(['ok', 'warn', 'error'].includes(check.status))
  }
})

test('备份形状按现有后端（backup_id / timestamp / *_size_bytes）加 kind；恢复产生回滚快照；删除后 404', async t => {
  const { call } = await startFixture(t)
  const list = (await call('/v1/config/backup/list')).body.data
  assert.equal(list.count, list.backups.length)
  for (const item of list.backups) {
    assert.match(item.backup_id, /^stella-\d{8}-\d{6}/)
    assert.match(item.timestamp, OFFSET)
    assert.equal(typeof item.backup_size_bytes, 'number')
    assert.ok(['manual', 'auto', 'rollback'].includes(item.kind))
  }

  const created = (await call('/v1/config/backup/create', 'POST')).body.data
  assert.equal(created.kind, 'manual')
  const restored = (await call(`/v1/config/backup/${created.backup_id}/restore`, 'POST')).body.data
  assert.equal(restored.restored, true)
  const after = (await call('/v1/config/backup/list')).body.data.backups
  assert.equal(after.find(item => item.backup_id === restored.rollback_backup_id).kind, 'rollback')

  assert.equal((await call(`/v1/config/backup/${created.backup_id}`, 'DELETE')).body.data.deleted, true)
  const gone = await call(`/v1/config/backup/${created.backup_id}`, 'DELETE')
  assert.equal(gone.status, 404)
  assert.equal(gone.body.error.code, 'NOT_FOUND')

  await call('/__fixture__/diagnostics?restore=fail')
  const failed = await call(`/v1/config/backup/${after[0].backup_id}/restore`, 'POST')
  assert.equal(failed.status, 503)
  assert.ok(failed.body.meta.request_id)
})

test('日志按 N6：source / level / q / before_id 由后端筛选；level 只作用于运行日志；非法参数 422', async t => {
  const { call } = await startFixture(t)
  const all = (await call('/v1/diagnostics/logs?page=1&pageSize=100')).body.data
  assert.ok(all.total > 100)
  const ids = all.items.map(item => item.id)
  assert.deepEqual(ids, [...ids].sort((a, b) => b - a))

  const runtime = (await call('/v1/diagnostics/logs?source=runtime&pageSize=100')).body.data.items
  assert.ok(runtime.length && runtime.every(item => item.stream === 'runtime'))
  const audit = (await call('/v1/diagnostics/logs?source=audit&pageSize=100')).body.data.items
  assert.ok(audit.length && audit.every(item => item.stream === 'audit' && typeof item.action === 'string'))

  const levels = (await call('/v1/diagnostics/logs?level=warn,error&pageSize=100')).body.data.items
  assert.ok(levels.length && levels.every(item => item.stream === 'runtime' && ['warn', 'error'].includes(item.level)))

  const query = (await call('/v1/diagnostics/logs?q=429&pageSize=100')).body.data.items
  assert.ok(query.length && query.every(item => item.message.includes('429')))

  const older = (await call('/v1/diagnostics/logs?before_id=50&pageSize=10')).body.data
  assert.equal(older.items[0].id, 49)
  assert.ok(older.items.every(item => item.id < 50))

  for (const bad of ['source=nope', 'level=fatal', 'source=audit&level=info', 'before_id=x']) {
    const response = await call(`/v1/diagnostics/logs?${bad}`)
    assert.equal(response.status, 422, bad)
    assert.equal(response.body.error.code, 'INVALID_INPUT')
  }
})

test('日志流：text/event-stream，首连 20 条，Last-Event-ID 续传不丢不重，筛选同样生效', async t => {
  const { base } = await startFixture(t, { FIXTURE_LOG_INTERVAL_MS: '100' })
  const first = await readEvents(base, '/v1/diagnostics/logs/stream', { count: 20 })
  assert.equal(first.status, 200)
  assert.match(first.contentType, /text\/event-stream/)
  assert.equal(first.events.length, 20)
  const ids = first.events.map(event => event.id)
  assert.deepEqual(ids, [...ids].sort((a, b) => a - b))
  assert.ok(first.events.every(event => event.data.id === event.id && OFFSET.test(event.data.occurred_at)))

  const lastId = ids.at(-1)
  const resumed = await readEvents(base, '/v1/diagnostics/logs/stream', { headers: { 'Last-Event-ID': String(lastId) }, count: 3 })
  assert.equal(resumed.events.length, 3)
  assert.equal(resumed.events[0].id, lastId + 1)

  const filtered = await readEvents(base, '/v1/diagnostics/logs/stream?source=runtime&level=error', { count: 2 })
  assert.ok(filtered.events.every(event => event.data.stream === 'runtime' && event.data.level === 'error'))

  const bad = await readEvents(base, '/v1/diagnostics/logs/stream', { headers: { 'Last-Event-ID': 'abc' }, count: 1 })
  assert.equal(bad.status, 422)
})

test('日志流控制：down 一律 503 且断开现有连接；flaky 失败指定次数后恢复；cut 断开后可续传', async t => {
  const { call, base } = await startFixture(t, { FIXTURE_LOG_INTERVAL_MS: '100' })
  await call('/__fixture__/diagnostics?stream=down')
  const down = await readEvents(base, '/v1/diagnostics/logs/stream', { count: 1 })
  assert.equal(down.status, 503)
  assert.equal(down.body.error.code, 'CORE_UNAVAILABLE')
  // 降级后的轮询仍然可用
  assert.equal((await call('/v1/diagnostics/logs?page=1&pageSize=5')).status, 200)

  await call('/__fixture__/diagnostics?stream=flaky&fails=2')
  assert.equal((await readEvents(base, '/v1/diagnostics/logs/stream', { count: 1 })).status, 503)
  assert.equal((await readEvents(base, '/v1/diagnostics/logs/stream', { count: 1 })).status, 503)
  assert.equal((await readEvents(base, '/v1/diagnostics/logs/stream', { count: 1 })).status, 200)
  assert.equal((await call('/__fixture__/diagnostics')).body.data.stream, 'up')

  // cut：连接中途被断开，读端应看到流结束
  const controller = new AbortController()
  const response = await fetch(`${base}/v1/diagnostics/logs/stream`, { signal: controller.signal })
  const reader = response.body.getReader()
  await reader.read()
  await call('/__fixture__/diagnostics?stream=cut')
  const ended = await Promise.race([
    (async () => {
      try {
        for (;;) {
          const { done } = await reader.read()
          if (done) return 'done'
        }
      } catch {
        return 'error'
      }
    })(),
    new Promise(resolve => setTimeout(() => resolve('timeout'), 2000))
  ])
  controller.abort()
  assert.notEqual(ended, 'timeout')

  const state = (await call('/__fixture__/diagnostics?emit=600')).body.data
  assert.ok(state.logs >= 700)
  assert.equal((await call('/__fixture__/diagnostics?stream=nope')).status, 422)
})

test('导出按 N6：source / from / to，带 Content-Disposition 文件名；from 晚于 to 为 422', async t => {
  const { call } = await startFixture(t)
  const from = encodeURIComponent('2026-11-08T03:00:00+08:00')
  const to = encodeURIComponent('2026-11-08T04:00:00+08:00')
  const exported = await call(`/v1/diagnostics/export?source=runtime&from=${from}&to=${to}`)
  assert.equal(exported.status, 200)
  assert.match(exported.headers.get('content-disposition'), /attachment; filename="stella-logs-runtime-\d{8}-\d{6}\.json"/)
  const data = exported.body.data
  assert.equal(data.source, 'runtime')
  assert.ok(data.items.length > 0)
  assert.ok(data.items.every(item => item.stream === 'runtime'))
  assert.ok(data.items.every(item => {
    const time = Date.parse(item.occurred_at)
    return time >= Date.parse('2026-11-08T03:00:00+08:00') && time <= Date.parse('2026-11-08T04:00:00+08:00')
  }))

  const both = (await call('/v1/diagnostics/export')).body.data
  assert.equal(both.source, 'all')
  // 不合契约的条目不进导出文件
  assert.ok(both.items.every(item => typeof item.occurred_at === 'string'))

  const reversed = await call(`/v1/diagnostics/export?from=${to}&to=${from}`)
  assert.equal(reversed.status, 422)
  assert.equal(reversed.body.error.details.field, 'from')
  assert.equal((await call('/v1/diagnostics/export?from=yesterday')).status, 422)
})
