/**
 * 冲浪 fixture（v1.2 G37）按 docs/D27-SURFING-CONTRACT.md §5、§6 返回：设置按角色、B 站登录整机一个、
 * PATCH 校验与只读字段、扫码登录的几种走向、念头池按 status 过滤与倒序。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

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
  return async (path, method = 'GET', body) => {
    const isForm = body instanceof FormData
    const response = await fetch(`${origin}${path}`, {
      method,
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
      headers: body === undefined || isForm ? undefined : { 'Content-Type': 'application/json' }
    })
    const type = response.headers.get('content-type') || ''
    return { status: response.status, type, body: type.includes('json') ? await response.json() : await response.text() }
  }
}


test('D27 §5：默认关；sources 里有 user_shared 和 bilibili；B 站登录整机一个；thought_counts 与列表一致', async t => {
  const call = await startFixture(t)
  const view = (await call('/v1/roles/default/surfing')).body.data
  assert.equal(view.enabled, false)
  assert.equal(view.daily_share_limit, 2)
  assert.deepEqual(view.sources.user_shared, { enabled: true })
  assert.deepEqual(Object.keys(view.sources.bilibili).sort(),
    ['daily_read_limit', 'enabled', 'logged_in_at', 'login_state', 'native_video', 'native_video_daily_limit', 'native_video_ready',
      'pause_reason', 'paused_until', 'up_uids', 'watch', 'watch_frames', 'zones'])
  assert.equal(view.sources.bilibili.watch_frames, true)
  assert.equal(view.sources.bilibili.native_video, false)
  assert.equal(view.sources.bilibili.native_video_daily_limit, 3)
  assert.equal(view.sources.bilibili.login_state, 'anonymous')
  const items = (await call('/v1/roles/default/surfing/thoughts')).body.data.items
  assert.equal(items.length, view.thought_counts.pending + view.thought_counts.shared + view.thought_counts.expired)
  assert.deepEqual(Object.keys(items[0]).sort(), ['created_at', 'expires_at', 'shared_count', 'source', 'status', 'thought', 'thought_id', 'title', 'url', 'watched'])
  assert.ok(items.every((item, i) => i === 0 || items[i - 1].created_at >= item.created_at), '按 created_at 倒序')
  const shared = (await call('/v1/roles/default/surfing/thoughts?status=shared')).body.data.items
  assert.ok(shared.length && shared.every(item => item.status === 'shared'))
  assert.equal((await call('/v1/roles/default/surfing/thoughts?limit=101')).status, 422)
  assert.equal((await call('/v1/roles/nope/surfing')).status, 404)
  await call('/__fixture__/surfing?bilibili=0')
  assert.equal((await call('/v1/roles/default/surfing')).body.data.sources.bilibili, undefined, '没有的来源不返回')
})

test('D27 §5 / §6.2：PATCH 合法值写入；超范围、只读字段、未知字段 422 SURFING_SETTINGS_INVALID', async t => {
  const call = await startFixture(t)
  const ok = await call('/v1/roles/default/surfing', 'PATCH', {
    enabled: true, daily_share_limit: 0,
    sources: { user_shared: { enabled: false }, bilibili: { enabled: true, zones: [36, 188], up_uids: ['546195'], daily_read_limit: 10 } }
  })
  assert.equal(ok.status, 200)
  assert.equal(ok.body.data.enabled, true)
  assert.deepEqual(ok.body.data.sources.bilibili.zones, [36, 188])
  assert.deepEqual(ok.body.data.sources.bilibili.up_uids, ['546195'])
  const bad = [
    [{ daily_share_limit: 6 }, 'daily_share_limit'],
    [{ sources: { bilibili: { login_state: 'logged_in' } } }, 'sources.bilibili.login_state'],
    [{ sources: { bilibili: { zones: [1, 2, 3, 4, 5, 6] } } }, 'sources.bilibili.zones'],
    [{ sources: { bilibili: { up_uids: ['space.bilibili.com/1'] } } }, 'sources.bilibili.up_uids'],
    [{ sources: { bilibili: { daily_read_limit: 0 } } }, 'sources.bilibili.daily_read_limit'],
    [{ surprise: true }, 'surprise']
  ]
  for (const [body, field] of bad) {
    const response = await call('/v1/roles/default/surfing', 'PATCH', body)
    assert.equal(response.status, 422, JSON.stringify(body))
    assert.equal(response.body.error.code, 'SURFING_SETTINGS_INVALID')
    assert.equal(response.body.error.details.field, field)
  }
  // 另一个角色的设置不受影响，登录状态相同
  const other = (await call('/v1/roles/shiroha/surfing')).body.data
  assert.equal(other.enabled, false)
})

test('D27 §6.3：扫码登录 waiting → scanned → logged_in；同时只能一个；退出 204；过期、预算、停用、连不上', async t => {
  const call = await startFixture(t)
  const started = await call('/v1/surfing/bilibili/login', 'POST')
  assert.equal(started.status, 200)
  assert.match(started.body.data.qr_image, /^data:image\//)
  assert.equal((await call('/v1/surfing/bilibili/login', 'POST')).body.error.code, 'BILIBILI_LOGIN_IN_PROGRESS')
  const states = []
  for (let i = 0; i < 4; i++) states.push((await call(`/v1/surfing/bilibili/login/${started.body.data.login_id}`)).body.data.state)
  assert.deepEqual(states, ['waiting', 'scanned', 'scanned', 'logged_in'])
  assert.equal((await call('/v1/roles/shiroha/surfing')).body.data.sources.bilibili.login_state, 'logged_in', '整机一个账号')
  assert.equal((await call(`/v1/surfing/bilibili/login/${started.body.data.login_id}`)).body.error.code, 'BILIBILI_LOGIN_NOT_FOUND')
  assert.equal((await call('/v1/surfing/bilibili/login', 'DELETE')).status, 204)
  assert.equal((await call('/v1/roles/default/surfing')).body.data.sources.bilibili.login_state, 'anonymous')

  await call('/__fixture__/surfing?login=expire')
  const expiring = (await call('/v1/surfing/bilibili/login', 'POST')).body.data
  await call(`/v1/surfing/bilibili/login/${expiring.login_id}`)
  assert.equal((await call(`/v1/surfing/bilibili/login/${expiring.login_id}`)).body.data.state, 'expired')

  for (const [mode, reason] of [['budget', 'BUDGET_EXHAUSTED'], ['paused', 'PAUSED'], ['upstream', 'UPSTREAM_ERROR']]) {
    await call(`/__fixture__/surfing?login=${mode}`)
    const refused = await call('/v1/surfing/bilibili/login', 'POST')
    assert.equal(refused.status, 503)
    assert.equal(refused.body.error.code, 'BILIBILI_UNAVAILABLE')
    assert.equal(refused.body.error.details.reason_code, reason)
    assert.equal(typeof refused.body.error.details.retry_at === 'string', reason !== 'UPSTREAM_ERROR')
  }
  await call('/__fixture__/surfing?paused=risk_control')
  const paused = (await call('/v1/roles/default/surfing')).body.data.sources.bilibili
  assert.equal(paused.pause_reason, 'risk_control')
  assert.ok(paused.paused_until)
})


test('D28 §4.2 / §6：原生视频要先通过测试；只读 native_video_ready 不能 PATCH；换模型后 ready 变 false 但开关保留', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/surfing?reset=1')
  const patch = bilibili => call('/v1/roles/default/surfing', 'PATCH', { sources: { bilibili } })

  assert.deepEqual((await call('/v1/surfing/video-input-test')).body.data, { status: 'untested' })
  const refused = await patch({ native_video: true })
  assert.equal(refused.status, 422)
  assert.equal(refused.body.error.code, 'SURFING_SETTINGS_INVALID')
  assert.equal(refused.body.error.details.reason, 'video_input_test_required')
  assert.equal((await patch({ native_video_ready: true })).status, 422)
  assert.equal((await patch({ native_video_daily_limit: 11 })).status, 422)
  assert.equal((await patch({ watch_frames: 'yes' })).status, 422)

  const run = await call('/v1/surfing/video-input-test', 'POST')
  assert.equal(run.status, 200)
  assert.equal(run.body.data.status, 'passed')
  assert.equal(run.body.data.valid, true)
  const tooSoon = await call('/v1/surfing/video-input-test', 'POST')
  assert.equal(tooSoon.status, 429)
  assert.equal(tooSoon.body.error.code, 'VIDEO_INPUT_TEST_TOO_SOON')
  assert.match(tooSoon.body.error.details.retry_at, /Z$/)

  const saved = await patch({ native_video: true, native_video_daily_limit: 5, watch_frames: true })
  assert.equal(saved.status, 200)
  assert.equal(saved.body.data.sources.bilibili.native_video_ready, true)
  assert.equal(saved.body.data.sources.bilibili.native_video_daily_limit, 5)

  await call('/__fixture__/surfing?video=stale')
  const stale = (await call('/v1/roles/default/surfing')).body.data.sources.bilibili
  assert.equal(stale.native_video, true)
  assert.equal(stale.native_video_ready, false)
  // 已经开着的再保存一遍不会被拒（D28 §4.2 只拦「改成 true」）
  assert.equal((await patch({ native_video: true, daily_read_limit: 4 })).status, 200)

  await call('/__fixture__/surfing?videorun=busy')
  assert.equal((await call('/v1/surfing/video-input-test', 'POST')).body.error.code, 'VIDEO_INPUT_TEST_RUNNING')
})

test('D28 §5：念头带 watched（native / frames / text_only / null）', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/surfing?reset=1')
  const items = (await call('/v1/roles/default/surfing/thoughts')).body.data.items
  assert.deepEqual(new Set(items.map(item => item.watched)), new Set(['native', 'frames', 'text_only', null]))
})

test('D28 §11.7（K69）：看视频的高级设置默认值、部分更新、越界 422', async t => {
  const call = await startFixture(t)
  const start = (await call('/v1/roles/default/surfing')).body.data.sources.bilibili.watch
  assert.deepEqual(start, { max_height: 360, max_download_mb: 48, fetch_seconds: 120, max_minutes: 10, frame_count: 0, model_timeout_seconds: 240 })
  await call('/v1/roles/default/surfing', 'PATCH', { sources: { bilibili: { watch: { max_height: 480 } } } })
  const ok = await call('/v1/roles/default/surfing', 'PATCH', { sources: { bilibili: { watch: { frame_count: 16 } } } })
  assert.equal(ok.status, 200)
  assert.deepEqual(ok.body.data.sources.bilibili.watch, { ...start, max_height: 480, frame_count: 16 })
  for (const [watch, field] of [[{ max_height: 1080 }, 'max_height'], [{ max_download_mb: 201 }, 'max_download_mb'],
    [{ frame_count: 3 }, 'frame_count'], [{ fetch_seconds: 29 }, 'fetch_seconds'], [{ surprise: 1 }, 'surprise']]) {
    const response = await call('/v1/roles/default/surfing', 'PATCH', { sources: { bilibili: { watch } } })
    assert.equal(response.status, 422, JSON.stringify(watch))
    assert.equal(response.body.error.details.field, `sources.bilibili.watch.${field}`)
  }
})
