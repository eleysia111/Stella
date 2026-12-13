/**
 * 模型日程（v1.1 G3）fixture 按 docs/N9-MODEL-SCHEDULE-CONTRACT.md 与 V1.1-PLAN §4.2 D1、D2 返回。
 * 锁住前端依赖的形状与语义：world-state 新字段、从当前时段开头重写、失败不改原计划、次数、版本与日界冲突、重放。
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
    const response = await fetch(`${origin}${path}`, {
      method,
      body: body === undefined ? undefined : JSON.stringify(body),
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }
    })
    const type = response.headers.get('content-type') || ''
    return { status: response.status, body: type.includes('json') ? await response.json() : await response.text() }
  }
}

const uuid = () => crypto.randomUUID()
const WORLD = '/v1/roles/shiroha/scope/desktop/world-state'
const REGEN = '/v1/roles/shiroha/schedule/regenerate'

test('world-state：带 plan_source、plan_revision、降级原因、剩余次数与主用户标记；legacy 时不带', async t => {
  const call = await startFixture(t)
  const world = (await call(WORLD)).body.data
  assert.equal(world.plan_source, 'seed_fallback')
  assert.equal(world.fallback_reason_code, 'PROVIDER_TIMEOUT')
  assert.equal(world.plan_revision, 1)
  assert.equal(world.regenerate_remaining, 3)
  assert.equal(world.primary_user_configured, false)
  assert.equal(world.channel_running, true)
  // D6：已保存的主用户与渠道是否运行无关，两个字段分开给
  await call('/__fixture__/schedule?primary=1&running=0')
  const stopped = (await call(WORLD)).body.data
  assert.equal(stopped.primary_user_configured, true)
  assert.equal(stopped.channel_running, false)
  await call('/__fixture__/schedule?legacy=1')
  const legacy = (await call(WORLD)).body.data
  assert.ok(!('plan_source' in legacy) && !('regenerate_remaining' in legacy))
})

test('D18：world-state 带 proactive_status（形状对齐 K23）；读不出为 null，旧后端不带', async t => {
  const call = await startFixture(t)
  const status = (await call(WORLD)).body.data.proactive_status
  assert.deepEqual(Object.keys(status).sort(), ['enabled', 'last_decision', 'quota_today', 'sent_today', 'tier', 'tier_source'])
  assert.deepEqual(Object.keys(status.last_decision).sort(), ['action', 'at', 'next_at', 'reason'])
  assert.match(status.last_decision.at, /\+08:00$/, '时间换成 Asia/Shanghai')
  assert.equal((await call('/__fixture__/schedule?proactive=bogus')).status, 422)
  await call('/__fixture__/schedule?proactive=null')
  assert.equal((await call(WORLD)).body.data.proactive_status, null)
  await call('/__fixture__/schedule?proactive=none')
  assert.equal('proactive_status' in (await call(WORLD)).body.data, false)
  await call('/__fixture__/schedule?proactive=no_target')
  const none = (await call(WORLD)).body.data.proactive_status
  assert.equal(none.tier, null)
  assert.equal(none.tier_source, null)
})

test('重新生成（D2）：当前时段一起重写，已结束的时段保留；次数减一；同 operation 重放', async t => {
  const call = await startFixture(t)
  const before = (await call(WORLD)).body.data
  const body = { operation_id: uuid(), day_key: before.day_key, expected_plan_revision: before.plan_revision }
  const result = (await call(REGEN, 'POST', body)).body.data
  assert.deepEqual(result.preserved_entry_ids, ['2026-11-05:fish_empty:early'])
  assert.equal(result.plan_source, 'model')
  assert.equal(result.plan_revision, 2)
  assert.equal(result.regenerate_remaining, 2)
  assert.deepEqual(result.entries.map(item => item.slot), ['early', 'afternoon', 'evening'])
  const after = (await call(WORLD)).body.data
  assert.notEqual(after.current_entry.material, before.current_entry.material)
  assert.equal(after.fallback_reason_code, null)
  const replay = (await call(REGEN, 'POST', body)).body.data
  assert.equal(replay.replayed, true)
  assert.equal(replay.plan_revision, 2)
  assert.equal((await call(REGEN, 'POST', { ...body, expected_plan_revision: 9 })).body.error.code, 'SCHEDULE_OPERATION_CONFLICT')
})

test('冲突与上限：旧版本 409、非当前逻辑日 409 带 current_day_key、次数用完 409', async t => {
  const call = await startFixture(t)
  assert.equal((await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-05', expected_plan_revision: 7 })).body.error.code, 'SCHEDULE_VERSION_CONFLICT')
  const stale = await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-04', expected_plan_revision: 1 })
  assert.equal(stale.body.error.code, 'SCHEDULE_DAY_NOT_CURRENT')
  assert.equal(stale.body.error.details.current_day_key, '2026-11-05')
  await call('/__fixture__/schedule?remaining=0')
  assert.equal((await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-05', expected_plan_revision: 1 })).body.error.code, 'SCHEDULE_REGENERATE_LIMIT_REACHED')
})

test('D9：跨时段活动给出 span_slots、current_entry.continues_from 与 continuations；重新生成截断', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/schedule?span=1')
  const world = (await call(WORLD)).body.data
  assert.ok(world.entries.every(item => Number.isInteger(item.span_slots)), '每条都有 span_slots')
  assert.equal(world.current_entry.entry_id, '2026-11-05:fish_one:noon')
  assert.equal(world.current_entry.continues_from, 'noon')
  assert.deepEqual(world.continuations, [{ slot: 'afternoon', entry_id: '2026-11-05:fish_one:noon', continues_from: 'noon' }])

  // 自己有条目的当前时段：continues_from 为 null
  await call('/__fixture__/schedule?span=0')
  const own = (await call(WORLD)).body.data
  assert.equal(own.current_entry.continues_from, null)
  assert.deepEqual(own.continuations, [])

  // Q1：从当前时段开始重新生成，跨进当前时段的部分截掉
  await call('/__fixture__/schedule?reset=1&span=1')
  const before = (await call(WORLD)).body.data
  const result = (await call(REGEN, 'POST', { operation_id: uuid(), day_key: before.day_key, expected_plan_revision: before.plan_revision })).body.data
  assert.equal(result.entries.find(item => item.activity_id === 'fish_one').span_slots, 1)
  const after = (await call(WORLD)).body.data
  assert.equal(after.current_entry.continues_from, null)
  assert.deepEqual(after.continuations, [])
})

test('D9：没有可安排的时段时 409 SCHEDULE_NOTHING_TO_REGENERATE，不占次数；校验失败带 slot / field', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/schedule?nothing=1')
  const nothing = await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-05', expected_plan_revision: 1 })
  assert.equal(nothing.status, 409)
  assert.equal(nothing.body.error.code, 'SCHEDULE_NOTHING_TO_REGENERATE')
  assert.equal((await call(WORLD)).body.data.regenerate_remaining, 3)

  await call('/__fixture__/schedule?nothing=0&fail=SCHEDULE_OUTPUT_INVALID&fail_slot=night&fail_field=entries[0].slot')
  const invalid = await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-05', expected_plan_revision: 1 })
  assert.equal(invalid.status, 422)
  assert.deepEqual(invalid.body.error.details, { slot: 'night', field: 'entries[0].slot' })
})

test('失败不改原计划、不耗次数：无供应商 503，校验失败 422', async t => {
  const call = await startFixture(t)
  const before = (await call(WORLD)).body.data
  await call('/__fixture__/schedule?fail=NO_ACTIVE_PROVIDER')
  const none = await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-05', expected_plan_revision: 1 })
  assert.equal(none.status, 503)
  assert.equal(none.body.error.code, 'NO_ACTIVE_PROVIDER')
  await call('/__fixture__/schedule?fail=SCHEDULE_OUTPUT_INVALID')
  assert.equal((await call(REGEN, 'POST', { operation_id: uuid(), day_key: '2026-11-05', expected_plan_revision: 1 })).status, 422)
  const after = (await call(WORLD)).body.data
  assert.deepEqual(after.entries, before.entries)
  assert.equal(after.regenerate_remaining, 3)
  assert.equal(after.plan_revision, 1)
})
