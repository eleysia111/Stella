/**
 * 微信渠道（v1.1 G4）fixture 按 docs/N8-WECHATAUTO-CONTRACT.md 第三稿返回。锁住前端依赖的形状与语义：
 * 设置脱敏与待重启、发现与账号选择、指引按已保存事实推步骤、D1 跳过「这就是我」、D4 换账号或文案升级重新确认风险、
 * 启用任务、事件流「收到 → 已回复」、D3「重试这条回复」的次数上限与失效、游标过期 410。
 * 另外直接加载 src/utils/channelEvents.ts，验证时间线与「需要处理的回复」的推导。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))

async function startFixture(t) {
  const child = spawn(process.execPath, [fixturePath], { env: { ...process.env, FIXTURE_PORT: '0' }, stdio: ['ignore', 'pipe', 'pipe'] })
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
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`fixture startup timed out: ${stderr}`)), 5000) })
  ])
  clearTimeout(timer)
  const origin = `http://127.0.0.1:${port}`
  const call = async (path, method = 'GET', body) => {
    const response = await fetch(`${origin}${path}`, {
      method,
      body: body === undefined ? undefined : JSON.stringify(body),
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }
    })
    const type = response.headers.get('content-type') || ''
    return { status: response.status, body: type.includes('json') ? await response.json() : await response.text() }
  }
  call.origin = origin
  return call
}

const BASE = '/v1/channels/wechatauto'
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

/** 打开事件流，收集事件；返回 { events, ready, close } */
async function openStream(origin, roleId, lastEventId) {
  const controller = new AbortController()
  const headers = lastEventId ? { 'Last-Event-ID': lastEventId } : {}
  const response = await fetch(`${origin}/api/v1/events/stream?role_id=${roleId}`, { headers, signal: controller.signal })
  const events = []
  if (!response.ok) return { status: response.status, body: await response.json(), events, close() {} }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  const pump = (async () => {
    try {
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let index
        while ((index = buffer.indexOf('\n\n')) >= 0) {
          const block = buffer.slice(0, index)
          buffer = buffer.slice(index + 2)
          const event = /^event: (.+)$/m.exec(block)?.[1]
          const data = /^data: (.+)$/m.exec(block)?.[1]
          if (event && data) events.push({ event, data: JSON.parse(data) })
        }
      }
    } catch {
      // 主动断开
    }
  })()
  return { status: response.status, events, close: () => { controller.abort(); return pump } }
}

async function waitFor(predicate, ms = 4000) {
  const started = Date.now()
  while (Date.now() - started < ms) {
    if (predicate()) return
    await sleep(40)
  }
  assert.fail('等待超时')
}

/** 从头走到启用前：发现 → 选账号 → 白名单 → 主用户（或跳过）→ 风险确认 */
async function setupThroughRisk(call, { skipPrimary = false } = {}) {
  const wizard = (await call(`${BASE}/wizard`, 'POST', {})).body.data
  const id = wizard.wizard_id
  const discovered = (await call(`${BASE}/discover?wizard_id=${id}`, 'POST', {})).body.data
  const account = discovered.account_candidates[0].account_ref
  await call(`${BASE}/settings?wizard_id=${id}`, 'PATCH', { account_ref: account })
  const conversations = (await call(`${BASE}/discover/conversations?wizard_id=${id}`, 'POST', { account_ref: account })).body.data.items
  const picked = conversations.filter(item => ['林小满', '海边读书会'].includes(item.label))
  await call(`${BASE}/settings?wizard_id=${id}`, 'PATCH', { allowlist: picked.map(({ conversation_ref, kind, label }) => ({ conversation_ref, kind, label })) })
  const me = picked.find(item => item.kind === 'private').conversation_ref
  await call(`${BASE}/settings?wizard_id=${id}`, 'PATCH', { primary_users: skipPrimary ? [] : [me] })
  const risk = (await call(`${BASE}/risk`)).body.data
  const acked = await call(`${BASE}/wizard/${id}/risk-ack`, 'POST', { text_version: risk.text_version })
  assert.equal(acked.status, 200)
  return { id, account, conversations, me, risk }
}

async function activate(call, id) {
  const accepted = await call(`${BASE}/wizard/${id}/activate`, 'POST', {})
  assert.equal(accepted.status, 202, JSON.stringify(accepted.body))
  const jobId = accepted.body.data.job_id
  for (let i = 0; i < 40; i++) {
    const job = (await call(`/v1/system/jobs/${jobId}`)).body.data
    if (job.status === 'succeeded' || job.status === 'failed') return job
    await sleep(100)
  }
  assert.fail('启用任务没有结束')
}

// ---------------------------------------------------------------- fixture 语义

test('设置默认脱敏：未配置、本地模式、空白名单不放行', async t => {
  const call = await startFixture(t)
  const settings = (await call(`${BASE}/settings`)).body.data
  assert.equal(settings.enabled, false)
  assert.equal(settings.mode, 'desktop-local')
  assert.deepEqual(settings.account, { configured: false, label: null, last4: null, account_ref: null })
  assert.deepEqual(settings.allowlist, [])
  assert.equal(settings.status, 'disconnected')
  assert.equal(JSON.stringify(settings).includes('wxid'), false, '不回显完整 wxid')
  const empty = await call(`${BASE}/settings`, 'PATCH', { allowlist: [] })
  assert.equal(empty.status, 422)
  assert.equal(empty.body.error.code, 'ALLOWLIST_REQUIRED')
  const enable = await call(`${BASE}/settings`, 'PATCH', { enabled: true })
  assert.equal(enable.body.error.code, 'WECHAT_ACCOUNT_SELECTION_REQUIRED')
})

test('发现：各失败码稳定，可重试的带 retryable；多账号必须由用户选', async t => {
  const call = await startFixture(t)
  const cases = [
    ['not_running', 409, 'WECHAT_NOT_RUNNING', true],
    ['not_logged_in', 409, 'WECHAT_NOT_LOGGED_IN', true],
    ['version_unsupported', 422, 'WECHAT_VERSION_UNSUPPORTED', false],
    ['bridge_unavailable', 503, 'CHANNEL_BRIDGE_UNAVAILABLE', true]
  ]
  for (const [mode, status, code, retryable] of cases) {
    await call(`/__fixture__/wechat?discover=${mode}`)
    const result = await call(`${BASE}/discover`, 'POST', {})
    assert.equal(result.status, status, mode)
    assert.equal(result.body.error.code, code)
    assert.equal(result.body.error.details.retryable, retryable)
    assert.equal(result.body.error.details.step, 'discover')
  }
  await call('/__fixture__/wechat?discover=multi_account')
  const multi = (await call(`${BASE}/discover`, 'POST', {})).body.data
  assert.equal(multi.selection_required, true)
  assert.equal(multi.account_candidates.length, 2)
  for (const item of multi.account_candidates) assert.match(item.account_ref, /^acct_[0-9a-f]{24}$/)
  const forged = await call(`${BASE}/settings`, 'PATCH', { account_ref: `acct_${'0'.repeat(24)}` })
  assert.equal(forged.body.error.code, 'WECHAT_ACCOUNT_SELECTION_REQUIRED')
})

test('指引按已保存事实推步骤；刷新（重新读取）停在同一步；修改标记 pending_restart', async t => {
  const call = await startFixture(t)
  const wizard = (await call(`${BASE}/wizard`, 'POST', {})).body.data
  assert.match(wizard.wizard_id, /^wiz_[0-9a-f]{24}$/)
  assert.equal(wizard.step, 'discover')
  const id = wizard.wizard_id
  const discovered = (await call(`${BASE}/discover?wizard_id=${id}`, 'POST', {})).body.data
  assert.equal((await call(`${BASE}/wizard/${id}`)).body.data.step, 'account')
  const saved = (await call(`${BASE}/settings?wizard_id=${id}`, 'PATCH', { account_ref: discovered.account_candidates[0].account_ref })).body.data
  assert.equal(saved.pending_restart, true)
  const view = (await call(`${BASE}/wizard/${id}`)).body.data
  assert.equal(view.step, 'allowlist')
  assert.deepEqual(view.completed_steps, ['prepare', 'discover', 'account'])
  const bad = await call(`${BASE}/settings?wizard_id=${id}`, 'PATCH', { allowlist: [] })
  assert.equal(bad.status, 422)
  const errored = (await call(`${BASE}/wizard/${id}`)).body.data
  assert.deepEqual(errored.error, { step: 'allowlist', reason_code: 'ALLOWLIST_REQUIRED', retryable: false })
  assert.equal((await call(`${BASE}/wizard/wiz_${'0'.repeat(24)}`)).status, 404)
})

test('D1：主用户可以跳过，跳过后照常启用；之后选人即取消跳过；群不能当主用户', async t => {
  const call = await startFixture(t)
  const { id, conversations } = await setupThroughRisk(call, { skipPrimary: true })
  let settings = (await call(`${BASE}/settings`)).body.data
  assert.equal(settings.primary_user_skipped, true)
  assert.equal(settings.primary_user, null)
  const job = await activate(call, id)
  assert.equal(job.status, 'succeeded')
  settings = (await call(`${BASE}/settings`)).body.data
  assert.equal(settings.status, 'connected')
  assert.equal(settings.mode, 'desktop-full')
  const group = conversations.find(item => item.kind === 'group').conversation_ref
  const invalid = await call(`${BASE}/settings`, 'PATCH', { primary_users: [group] })
  assert.equal(invalid.body.error.code, 'PRIMARY_USER_SCOPE_INVALID')
  const me = conversations.find(item => item.label === '林小满').conversation_ref
  settings = (await call(`${BASE}/settings`, 'PATCH', { primary_users: [me] })).body.data
  assert.equal(settings.primary_user_skipped, false)
  assert.equal(settings.primary_user.label, '林小满')
})

test('D16：最低关系等级默认 close，改了立即生效不用重启，跳过主用户也照样保存；档位策略可以不给', async t => {
  const call = await startFixture(t)
  let settings = (await call(`${BASE}/settings`)).body.data
  assert.equal(settings.primary_user_min_tier, 'close')
  assert.deepEqual(settings.relationship_tier_policies.close, { nominal_quota: 3, hard_cap: 5, min_silence_seconds: 7200 })
  const { me } = await setupThroughRisk(call, { skipPrimary: true })
  const before = (await call(`${BASE}/settings`)).body.data.pending_restart
  settings = (await call(`${BASE}/settings`, 'PATCH', { primary_user_min_tier: 'stranger' })).body.data
  assert.equal(settings.primary_user_min_tier, 'stranger')
  assert.equal(settings.primary_user_skipped, true)
  assert.equal(settings.pending_restart, before, '改最低等级不需要重启')
  settings = (await call(`${BASE}/settings`, 'PATCH', { primary_users: [me] })).body.data
  assert.equal(settings.primary_user_min_tier, 'stranger', '换主用户不重置最低等级')
  const invalid = await call(`${BASE}/settings`, 'PATCH', { primary_user_min_tier: 'best_friend' })
  assert.equal(invalid.status, 422)
  assert.equal(invalid.body.error.code, 'INVALID_INPUT')
  await call('/__fixture__/wechat?policies=none')
  settings = (await call(`${BASE}/settings`)).body.data
  assert.deepEqual(settings.relationship_tier_policies, {})
})

test('D4：风险只确认一次；换账号或文案升级后要重新确认，同账号重启不需要', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/wechat?discover=multi_account')
  const { id, account } = await setupThroughRisk(call)
  assert.equal((await call(`${BASE}/wizard/${id}`)).body.data.step, 'activate')
  // 同账号再次 discover、重启都不影响确认
  await call(`${BASE}/discover`, 'POST', {})
  assert.equal((await activate(call, id)).status, 'succeeded')
  const restart = await call(`${BASE}/restart`, 'POST', {})
  assert.equal(restart.status, 202)
  // 换账号：白名单、主用户与风险确认一并作废
  const other = (await call(`${BASE}/discover`, 'POST', {})).body.data.account_candidates.find(item => item.account_ref !== account)
  const switched = (await call(`${BASE}/settings?wizard_id=${id}`, 'PATCH', { account_ref: other.account_ref })).body.data
  assert.equal(switched.risk_ack, null)
  assert.deepEqual(switched.allowlist, [])
  const blocked = await call(`${BASE}/wizard/${id}/activate`, 'POST', {})
  assert.equal(blocked.body.error.code, 'RISK_ACK_REQUIRED')
  // 文案版本过期的确认无效
  await call('/__fixture__/wechat?preset=risk_outdated')
  const outdated = (await call(`${BASE}/settings`)).body.data
  assert.notEqual(outdated.risk_ack.version, (await call(`${BASE}/risk`)).body.data.text_version)
  const wizard = (await call(`${BASE}/wizard`, 'POST', {})).body.data
  await call(`${BASE}/discover?wizard_id=${wizard.wizard_id}`, 'POST', {})
  assert.equal((await call(`${BASE}/wizard/${wizard.wizard_id}`)).body.data.step, 'risk_ack')
  const stale = await call(`${BASE}/wizard/${wizard.wizard_id}/risk-ack`, 'POST', { text_version: 'n8-2026-11-15' })
  assert.equal(stale.body.error.code, 'RISK_ACK_REQUIRED')
})

test('启用失败：任务 failed 并回到本地模式，指引停在 activate 并给出错误码', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/wechat?activate=fail')
  const { id } = await setupThroughRisk(call)
  const job = await activate(call, id)
  assert.equal(job.status, 'failed')
  assert.equal(job.error.code, 'CHANNEL_START_FAILED')
  const view = (await call(`${BASE}/wizard/${id}`)).body.data
  assert.equal(view.step, 'activate')
  assert.equal(view.error.reason_code, 'CHANNEL_START_FAILED')
  assert.equal((await call(`${BASE}/settings`)).body.data.mode, 'desktop-local')
})

test('事件流：首连不补历史；入站与回复实时到达，指引第一条消息通过；Last-Event-ID 续接', async t => {
  const call = await startFixture(t)
  const { id } = await setupThroughRisk(call)
  const stream = await openStream(call.origin, 'default')
  assert.equal(stream.status, 200)
  await activate(call, id)
  await waitFor(() => stream.events.some(item => item.event === 'channel.status_changed' && item.data.data.status === 'connected'))
  assert.equal(stream.events[0].event, 'stream.ready')
  await call('/__fixture__/wechat/inbound', 'POST', { text: '在吗，今天降温了' })
  await waitFor(() => stream.events.some(item => item.event === 'wechat.reply_sent'))
  const inbound = stream.events.find(item => item.event === 'wechat.inbound_message').data
  assert.equal(inbound.scope_id, 'wechatauto-private')
  assert.equal(inbound.data.sender_label, '林小满')
  const reply = stream.events.find(item => item.event === 'wechat.reply_sent').data
  assert.deepEqual(reply.data.source_message_ids, [inbound.data.message_id])
  assert.equal(reply.data.verified, true)
  const view = (await call(`${BASE}/wizard/${id}`)).body.data
  assert.equal(view.step, 'completed')
  assert.deepEqual({ received: view.first_message.received, replied: view.first_message.replied }, { received: true, replied: true })

  // G26：只发表情时 text 为空，media 写明读没读到（D17 补充）
  await call('/__fixture__/wechat/inbound', 'POST', { media: [{ kind: 'emoji', status: 'unavailable', reason: 'download_failed' }] })
  await waitFor(() => stream.events.filter(item => item.event === 'wechat.inbound_message').length === 2)
  const emoji = stream.events.filter(item => item.event === 'wechat.inbound_message')[1].data.data
  assert.equal(emoji.text, '')
  assert.deepEqual(emoji.media, [{ kind: 'emoji', status: 'unavailable', reason: 'download_failed' }])
  await stream.close()

  const lastId = reply.id
  await call('/__fixture__/wechat/event', 'POST', { event: 'schedule.changed', data: { day_key: '2026-11-16', kind: 'regenerated', plan_source: 'model', plan_revision: 3 } })
  const resumed = await openStream(call.origin, 'default', lastId)
  await waitFor(() => resumed.events.some(item => item.event !== 'stream.ready'))
  assert.ok(resumed.events.filter(item => item.event !== 'stream.ready').every(item => Number(item.data.id.slice(4)) > Number(lastId.slice(4))))
  await resumed.close()

  await call('/__fixture__/wechat/expire')
  const expired = await openStream(call.origin, 'default', lastId)
  assert.equal(expired.status, 410)
  assert.equal(expired.body.error.code, 'EVENT_CURSOR_EXPIRED')
})

test('第一条消息超时可重试，不影响已启用的渠道', async t => {
  const call = await startFixture(t)
  const { id } = await setupThroughRisk(call)
  await activate(call, id)
  await call('/__fixture__/wechat?first_message_deadline=past')
  const timeout = (await call(`${BASE}/wizard/${id}`)).body.data
  assert.equal(timeout.step, 'first_message')
  assert.deepEqual(timeout.error, { step: 'first_message', reason_code: 'WECHAT_FIRST_MESSAGE_TIMEOUT', retryable: true })
  assert.equal((await call(`${BASE}/settings`)).body.data.status, 'connected')
  const again = (await call(`${BASE}/wizard/${id}/first-message/retry`, 'POST', {})).body.data
  assert.equal(again.error, null)
  assert.equal(again.first_message.received, false)
})

test('D3：确定未发出的回复带 failure_id，可重试并以读回成功收尾；失败后再试，超过 3 次拒绝', async t => {
  const call = await startFixture(t)
  const { id } = await setupThroughRisk(call)
  await activate(call, id)
  const stream = await openStream(call.origin, 'default')
  await call('/__fixture__/wechat?reply=failed')
  await call('/__fixture__/wechat/inbound', 'POST', {})
  await waitFor(() => stream.events.some(item => item.event === 'run.log' && item.data.data.code === 'WECHAT_SEND_FAILED'))
  const failure = stream.events.find(item => item.event === 'run.log' && item.data.data.code === 'WECHAT_SEND_FAILED').data.data
  assert.match(failure.failure_id, /^rfail_[0-9a-f]{24}$/)
  assert.equal(failure.retryable, true)

  await call('/__fixture__/wechat?retry=fail')
  for (let attempt = 1; attempt <= 3; attempt++) {
    const result = await call(`${BASE}/replies/${failure.failure_id}/retry`, 'POST', {})
    assert.equal(result.status, 502)
    assert.equal(result.body.error.code, 'WECHAT_SEND_FAILED')
    assert.equal(result.body.error.details.retryable, attempt < 3)
  }
  const limited = await call(`${BASE}/replies/${failure.failure_id}/retry`, 'POST', {})
  assert.equal(limited.status, 409)
  assert.equal(limited.body.error.code, 'REPLY_RETRY_LIMIT_REACHED')

  // 第二条失败：重试一次即成功，事件流发 reply_sent（retried:true），该失败随即失效
  await call('/__fixture__/wechat/inbound', 'POST', { text: '还在吗' })
  await waitFor(() => stream.events.filter(item => item.event === 'run.log' && item.data.data.failure_id).length === 2)
  const second = stream.events.filter(item => item.event === 'run.log' && item.data.data.failure_id)[1].data.data
  await call('/__fixture__/wechat?retry=ok')
  const ok = await call(`${BASE}/replies/${second.failure_id}/retry`, 'POST', {})
  assert.equal(ok.status, 200)
  assert.deepEqual({ verified: ok.body.data.verified, attempts: ok.body.data.attempts }, { verified: true, attempts: 1 })
  await waitFor(() => stream.events.some(item => item.event === 'wechat.reply_sent' && item.data.data.retried === true))
  const gone = await call(`${BASE}/replies/${second.failure_id}/retry`, 'POST', {})
  assert.equal(gone.body.error.code, 'REPLY_RETRY_NOT_FOUND')
  await stream.close()
})

test('结果不明的回复不给 failure_id，渠道降级并停在指引的 first_message 错误', async t => {
  const call = await startFixture(t)
  const { id } = await setupThroughRisk(call)
  await activate(call, id)
  const stream = await openStream(call.origin, 'default')
  await call('/__fixture__/wechat?reply=unconfirmed')
  await call('/__fixture__/wechat/inbound', 'POST', {})
  await waitFor(() => stream.events.some(item => item.event === 'run.log' && item.data.data.code === 'WECHAT_SEND_UNCONFIRMED'))
  const log = stream.events.find(item => item.event === 'run.log' && item.data.data.code === 'WECHAT_SEND_UNCONFIRMED').data.data
  assert.equal('failure_id' in log, false)
  const view = (await call(`${BASE}/wizard/${id}`)).body.data
  assert.equal(view.error.reason_code, 'WECHAT_SEND_UNCONFIRMED')
  assert.equal((await call(`${BASE}/settings`)).body.data.status, 'degraded')
  await stream.close()
})

test('G27 / K29：结果不明后发送暂停；「我已核对，继续发送」解除并回到 connected；核对中 503 可重试；没运行时 503', async t => {
  const call = await startFixture(t)
  const off = await call(`${BASE}/sends/resume`, 'POST')
  assert.deepEqual([off.status, off.body.error.code], [503, 'CHANNEL_CAPABILITY_DEGRADED'])
  const { id } = await setupThroughRisk(call)
  await activate(call, id)
  await call('/__fixture__/wechat?reply=unconfirmed')
  await call('/__fixture__/wechat/inbound', 'POST', { text: '在吗', reply_delay_ms: 50 })
  for (let i = 0; i < 50 && (await call(`${BASE}/status`)).body.data.status !== 'degraded'; i++) await sleep(50)
  const paused = (await call(`${BASE}/status`)).body.data
  assert.deepEqual([paused.status, paused.reason_code], ['degraded', 'WECHAT_SEND_UNCONFIRMED'])

  await call('/__fixture__/wechat?resume=busy')
  const busy = await call(`${BASE}/sends/resume`, 'POST')
  assert.deepEqual([busy.status, busy.body.error.details.retryable], [503, true])
  await call('/__fixture__/wechat?resume=ok')
  const resumed = (await call(`${BASE}/sends/resume`, 'POST')).body.data
  assert.deepEqual([resumed.status, resumed.reason_code, resumed.resumed], ['connected', null, true])
  const again = (await call(`${BASE}/sends/resume`, 'POST')).body.data
  assert.deepEqual([again.status, again.resumed], ['connected', false], '没有熔断时什么都不改')
})

test('停用是立即停止：不删配置，状态回到 disconnected', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/wechat?preset=connected')
  const stopped = (await call(`${BASE}/settings`, 'PATCH', { enabled: false })).body.data
  assert.equal(stopped.enabled, false)
  assert.equal(stopped.status, 'disconnected')
  assert.equal(stopped.allowlist.length, 3)
  assert.equal(stopped.account.configured, true)
})

// ---------------------------------------------------------------- 事件推导（src/utils/channelEvents.ts）

async function loadEvents() {
  const source = await readFile(new URL('../src/utils/channelEvents.ts', import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
  const module = { exports: {} }
  vm.runInNewContext(outputText, { module, exports: module.exports, JSON, Date, Number, Map, Set, Object, String, Math }, { filename: 'channelEvents.ts' })
  return module.exports
}

/** vm 里建的数组不是本 realm 的 Array，deepEqual 前转成普通值 */
const plain = value => JSON.parse(JSON.stringify(value))
const kinds = line => plain(line.map(item => item.kind))

const evt = (seq, event, data, scope = 'wechatauto-private', at = `2026-11-16T20:14:${String(seq).padStart(2, '0')}+08:00`) =>
  ({ id: `evt_${seq}`, event, occurred_at: at, role_id: 'shiroha', scope_id: scope, data })

test('事件解析：缺必填字段或名字不符的丢弃；stream.ready 不是业务事件', async () => {
  const lib = await loadEvents()
  const good = evt(1, 'mood.changed', { entity_id: 'conv_x', day_key: '2026-11-16', label: '安心', delta: 0.1 })
  assert.equal(lib.parseChannelEvent({ event: 'mood.changed', data: JSON.stringify(good) }).id, 'evt_1')
  assert.equal(lib.parseChannelEvent({ event: 'mood.changed', data: JSON.stringify({ ...good, data: { label: 'x' } }) }), null)
  assert.equal(lib.parseChannelEvent({ event: 'memory.written', data: JSON.stringify(good) }), null)
  assert.equal(lib.parseChannelEvent({ event: 'stream.ready', data: '{}' }), null)
  assert.equal(lib.parseChannelEvent({ event: 'mood.changed', data: 'not json' }), null)
  assert.deepEqual(plain(lib.affectedResources(good)), ['mood'])
  // D24 §7.7：帧里的 scope_id 只表示私聊还是群聊，过滤只看角色
  assert.equal(lib.eventMatches({ ...good, scope_id: null }, 'shiroha'), true)
  assert.equal(lib.eventMatches({ ...good, scope_id: 'wechatauto-group' }, 'shiroha'), true, '群聊事件同样属于这个角色')
  assert.equal(lib.eventMatches(good, 'other'), false, '不能拿别的角色的事件')
})

test('第一条消息时间线：监听 → 收到 → 正在想 → 已回复；失败与结果不明分开', async () => {
  const lib = await loadEvents()
  const since = '2026-11-16T20:13:40+08:00'
  const inbound = evt(3, 'wechat.inbound_message', { message_id: 'm1', entity_id: 'c1', conversation_kind: 'private', sender_label: '林小满', text: '在吗', received_at: '2026-11-16T20:14:03+08:00' })
  assert.deepEqual(kinds(lib.firstMessageTimeline([], since)), ['listening'])
  assert.deepEqual(kinds(lib.firstMessageTimeline([inbound], since)), ['listening', 'received', 'thinking'])
  const reply = evt(9, 'wechat.reply_sent', { message_id: 'm1', source_message_ids: ['m1'], reply_id: 'r1', entity_id: 'c1', text_preview: '在呀', sent_at: '2026-11-16T20:14:09+08:00', verified: true })
  const done = lib.firstMessageTimeline([inbound, reply], since)
  assert.deepEqual(kinds(done), ['listening', 'received', 'replied'])
  assert.equal(done[2].elapsedSeconds, 6)
  const failed = evt(8, 'run.log', { level: 'error', code: 'WECHAT_SEND_FAILED', message: '回复发送失败', job_id: null, message_id: 'm1', failure_id: 'rfail_1', retryable: true })
  const failedLine = lib.firstMessageTimeline([inbound, failed], since)
  assert.equal(failedLine[2].kind, 'failed')
  assert.equal(failedLine[2].retryable, true)
  const unconfirmed = evt(8, 'run.log', { level: 'error', code: 'WECHAT_SEND_UNCONFIRMED', message: 'x', job_id: null, message_id: 'm1' })
  const unconfirmedLine = lib.firstMessageTimeline([inbound, unconfirmed], since)
  assert.equal(unconfirmedLine[2].kind, 'unconfirmed')
  assert.equal(unconfirmedLine[2].retryable, false)
  // 重试成功后时间线以回复收尾
  assert.equal(lib.firstMessageTimeline([inbound, failed, { ...reply, data: { ...reply.data, retried: true } }], since)[2].retried, true)
  // 监听开启之前的入站不算
  assert.deepEqual(kinds(lib.firstMessageTimeline([inbound], '2026-11-16T20:15:00+08:00')), ['listening'])
  // G26：收到的表情、图片随时间线带出；旧后端没有 media 时为空数组
  assert.deepEqual(plain(lib.firstMessageTimeline([inbound], since)[1].media), [])
  const media = [{ kind: 'image', status: 'unavailable', reason: 'key_missing' }]
  const withMedia = evt(3, 'wechat.inbound_message', { ...inbound.data, text: '', media })
  assert.deepEqual(plain(lib.firstMessageTimeline([withMedia], since)[1].media), media)
})

test('G28 / K30：自动重发过一次仍失败的回复带 autoResent；旧后端没有字段时为 false', async () => {
  const lib = await loadEvents()
  const fail = (seq, message, failure, extra) => evt(seq, 'run.log', { level: 'error', code: 'WECHAT_SEND_FAILED', message: 'x', job_id: null, message_id: message, failure_id: failure, retryable: true, ...extra })
  const items = lib.openReplyFailures([fail(1, 'm1', 'rfail_a'), fail(2, 'm2', 'rfail_b', { auto_resent: true })])
  assert.deepEqual(plain(items.map(item => [item.failureId, item.autoResent])), [['rfail_a', false], ['rfail_b', true]])
})

test('G28 / K30：输入框里有别人的文字时保持暂停，status 带 send_hold_reason=foreign_input；解除后清空', async t => {
  const call = await startFixture(t)
  const { id } = await setupThroughRisk(call)
  await activate(call, id)
  await call('/__fixture__/wechat?reply=foreign')
  await call('/__fixture__/wechat/inbound', 'POST', { text: '在吗', reply_delay_ms: 50 })
  for (let i = 0; i < 50 && (await call(`${BASE}/status`)).body.data.status !== 'degraded'; i++) await sleep(50)
  const paused = (await call(`${BASE}/status`)).body.data
  assert.deepEqual([paused.status, paused.reason_code, paused.send_hold_reason], ['degraded', 'WECHAT_SEND_UNCONFIRMED', 'foreign_input'])
  const resumed = (await call(`${BASE}/sends/resume`, 'POST')).body.data
  assert.deepEqual([resumed.status, resumed.send_hold_reason, resumed.resumed], ['connected', null, true])
})

test('需要处理的回复：只列带 failure_id 的失败；同一条回复成功或渠道停下后不再列出', async () => {
  const lib = await loadEvents()
  const fail = (seq, message, failure) => evt(seq, 'run.log', { level: 'error', code: 'WECHAT_SEND_FAILED', message: 'x', job_id: null, message_id: message, failure_id: failure, retryable: true })
  const unconfirmed = evt(2, 'run.log', { level: 'error', code: 'WECHAT_SEND_UNCONFIRMED', message: 'x', job_id: null, message_id: 'm2' })
  const retryLog = evt(3, 'run.log', { level: 'warning', code: 'WECHAT_SEND_FAILED', message: '重试回复没有发出', job_id: null }, null)
  const events = [fail(1, 'm1', 'rfail_a'), unconfirmed, retryLog, fail(4, 'm3', 'rfail_b')]
  assert.deepEqual(plain(lib.openReplyFailures(events).map(item => item.failureId)), ['rfail_a', 'rfail_b'])
  const sent = evt(5, 'wechat.reply_sent', { message_id: 'm1', source_message_ids: ['m1'], reply_id: 'r', entity_id: 'c', text_preview: 'x', sent_at: null, verified: true, retried: true })
  assert.deepEqual(plain(lib.openReplyFailures([...events, sent]).map(item => item.failureId)), ['rfail_b'])
  const stopped = evt(6, 'channel.status_changed', { status: 'disconnected', reason_code: null, capabilities: {} }, null)
  assert.deepEqual(plain(lib.openReplyFailures([...events, stopped])), [])
})

test('G33 / K36 / K54：账号不符时停在 awaiting_account + WECHAT_ACCOUNT_MISMATCH，本地模式，风险确认保留', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/wechat?preset=account_mismatch')
  const status = (await call(`${BASE}/status`)).body.data
  assert.equal(status.status, 'awaiting_account')
  assert.equal(status.reason_code, 'WECHAT_ACCOUNT_MISMATCH')
  assert.equal(status.capabilities.channels, false)
  const settings = (await call(`${BASE}/settings`)).body.data
  assert.notEqual(settings.risk_ack, null, 'K54：账号不符不再作废风险确认')
  assert.equal(settings.reason_code, 'WECHAT_ACCOUNT_MISMATCH')
})

test('G38 / K54：重新检测——还是别的号仍停着；读不到换成 IDENTITY_UNAVAILABLE；换回选定账号恢复 connected 且风险确认还在；不在等账号时原样返回', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/wechat?preset=account_mismatch&recheck=mismatch')
  let view = (await call(`${BASE}/account/recheck`, 'POST')).body.data
  assert.equal(view.reason_code, 'WECHAT_ACCOUNT_MISMATCH')
  assert.equal(view.status, 'awaiting_account')
  await call('/__fixture__/wechat?recheck=unavailable')
  view = (await call(`${BASE}/account/recheck`, 'POST')).body.data
  assert.equal(view.reason_code, 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE')
  assert.equal(view.identity_step, 'module_not_found')
  await call('/__fixture__/wechat?recheck=busy')
  assert.equal((await call(`${BASE}/account/recheck`, 'POST')).body.data.reason_code, 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE', '正在检测时不排队')
  await call('/__fixture__/wechat?recheck=matched')
  view = (await call(`${BASE}/account/recheck`, 'POST')).body.data
  assert.equal(view.status, 'connected')
  assert.equal(view.reason_code, null)
  assert.equal(view.capabilities.mode, 'desktop-full')
  assert.notEqual((await call(`${BASE}/settings`)).body.data.risk_ack, null)
  assert.equal((await call(`${BASE}/account/recheck`, 'POST')).body.data.status, 'connected', '不在等账号时原样返回')
})

test('G34 / K42：读不到登录账号停在 awaiting_account，带 identity_step；启动时读不到，任务失败码为该码', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/wechat?preset=identity_unavailable')
  const status = (await call(`${BASE}/status`)).body.data
  assert.equal(status.status, 'awaiting_account')
  assert.equal(status.reason_code, 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE')
  assert.equal(status.identity_step, 'pointer_invalid')
  const settings = (await call(`${BASE}/settings`)).body.data
  assert.equal(settings.identity_step, 'pointer_invalid')
  // 账号没换，只是没读到：风险确认保留
  assert.notEqual(settings.risk_ack, null)
  // 其余状态 identity_step 为 null
  await call('/__fixture__/wechat?preset=account_mismatch')
  assert.equal((await call(`${BASE}/status`)).body.data.identity_step, null)

  await call('/__fixture__/wechat?preset=connected&activate=identity')
  const accepted = (await call(`${BASE}/restart`, 'POST', {})).body.data
  let job
  for (let i = 0; i < 40; i++) {
    job = (await call(`/v1/system/jobs/${accepted.job_id}`)).body.data
    if (job.status === 'failed' || job.status === 'succeeded') break
    await new Promise(resolve => setTimeout(resolve, 100))
  }
  assert.equal(job.status, 'failed')
  assert.equal(job.error.code, 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE')
  const after = (await call(`${BASE}/status`)).body.data
  assert.equal(after.status, 'awaiting_account')
  assert.equal(after.identity_step, 'module_not_found')
})

test('D26 §7：对话自然收尾默认开，可以关；后两项数字有范围', async t => {
  const call = await startFixture(t)
  let settings = (await call(`${BASE}/settings`)).body.data
  assert.equal(settings.advanced.natural_end_enabled, true)
  assert.equal(settings.advanced.natural_end_gap_hours, 6)
  assert.equal(settings.advanced.natural_end_busy_cooldown_hours, 3)
  settings = (await call(`${BASE}/settings`, 'PATCH', { advanced: { natural_end_enabled: false } })).body.data
  assert.equal(settings.advanced.natural_end_enabled, false)
  const invalid = await call(`${BASE}/settings`, 'PATCH', { advanced: { natural_end_gap_hours: 48 } })
  assert.equal(invalid.status, 422)
  assert.equal((await call(`${BASE}/settings`, 'PATCH', { advanced: { natural_end_enabled: 'no' } })).status, 422)
})
