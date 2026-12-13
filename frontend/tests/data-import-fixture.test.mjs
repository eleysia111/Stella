/**
 * 一次性导入已有数据（v1.1 G5）fixture 与后端 K4b 同形（backend/app/data_import.py）。锁住前端依赖的语义：
 * 预览按表计数、scope 行用 mapping 表示状态、四种 blocking、错误带 reason_code、提交只回 job_id 和 status、
 * job 的 status/stage 取值、冲突全量回滚、成功后可撤销且只能撤销一次、job 带 deduplicated_count。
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
  return async (path, method = 'GET', body) => {
    const response = await fetch(`http://127.0.0.1:${port}${path}`, {
      method,
      body: body === undefined ? undefined : JSON.stringify(body),
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }
    })
    return { status: response.status, body: await response.json() }
  }
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const preview = (call, source_dir, extra = {}) =>
  call('/v1/data-imports/preview', 'POST', { source_dir, format: 'stella-v1', target_role_id: 'default', ...extra })
const commit = (call, data, source_dir, override = {}) =>
  call('/v1/data-imports', 'POST', { preview_id: data.preview_id, confirm_token: data.confirm_token, confirm_source_dir: source_dir, ...override })

async function finish(call, jobId) {
  const stages = []
  for (let i = 0; i < 40; i++) {
    const job = (await call(`/v1/data-imports/${jobId}`)).body.data
    stages.push(job.stage)
    if (job.status === 'succeeded' || job.status === 'failed') return Object.assign(job, { seen: stages })
    await sleep(150)
  }
  assert.fail('导入任务没有结束')
}

test('预览：wechatauto 前缀 mapping=identity，按表给 new/duplicate/conflict 与 totals，可以导入', async t => {
  const call = await startFixture(t)
  const result = await preview(call, 'D:\\stella')
  assert.equal(result.status, 200)
  const data = result.body.data
  assert.match(data.preview_id, /^imp_[0-9a-f]{24}$/)
  assert.ok(data.confirm_token.length >= 16)
  assert.equal(data.target_role_id, 'default')
  assert.equal(data.source_dir, undefined)
  assert.deepEqual(data.scopes.map(row => [row.source_scope, row.kind, row.target_scope, row.mapping]), [
    // D24 §8：私聊和群聊都并入 wechatauto
    ['wechatauto-group', 'group', 'wechatauto', 'identity'],
    ['wechatauto-private', 'private', 'wechatauto', 'identity']
  ])
  assert.equal(data.tables.length, 21)
  assert.deepEqual(data.tables[0], { table: 'memories', new: 1184, duplicate: 12, conflict: 0 })
  assert.deepEqual(Object.keys(data.totals), ['new', 'duplicate', 'conflict'])
  assert.equal(data.totals.duplicate, 12)
  assert.equal(data.deduplicated_count, data.totals.duplicate)
  assert.deepEqual(data.roles, [{ role_id: 'default', rows: 5702 }, { role_id: null, rows: 56 }])
  assert.deepEqual([data.blocking, data.can_import, data.conflicts], [[], true, []])
  assert.ok(data.skipped_tables.includes('conversation_inbox'))
})

test('源目录与目标角色校验：DATA_IMPORT_INVALID，details.reason_code 给原因', async t => {
  const call = await startFixture(t)
  const cases = [
    ['stella', {}, 'SOURCE_PATH_INVALID'],
    ['D:\\nowhere', {}, 'SOURCE_NOT_FOUND'],
    ['D:\\stella-locked', {}, 'SOURCE_LOCKED'],
    ['D:\\stella', { target_role_id: 'old-friend' }, 'TARGET_ROLE_NOT_FOUND']
  ]
  for (const [dir, extra, reason] of cases) {
    const result = await preview(call, dir, extra)
    assert.equal(result.status, 422, dir)
    assert.equal(result.body.error.code, 'DATA_IMPORT_INVALID')
    assert.equal(result.body.error.details.reason_code, reason)
  }
})

test('前缀不是 wechatauto：mapping=required 阻塞；确认并入 wechatauto 后可导入；目标不是 wechatauto 被拒（D24 §8）', async t => {
  const call = await startFixture(t)
  const first = (await preview(call, 'D:\\stella-old')).body.data
  assert.deepEqual(first.scopes.map(row => [row.source_scope, row.mapping, row.target_scope]), [
    ['legacy', 'not_importable', null],
    ['stella-group', 'required', 'wechatauto'],
    ['stella-private', 'required', 'wechatauto']
  ])
  assert.deepEqual([first.blocking, first.can_import, first.totals.new], [['SCOPE_MAPPING_REQUIRED'], false, 0])
  assert.equal((await commit(call, first, 'D:\\stella-old')).body.error.details.reason_code, 'PREVIEW_BLOCKED')
  const wrong = await preview(call, 'D:\\stella-old', { scope_mapping: { 'stella-group': 'wechatauto-private' } })
  assert.equal(wrong.body.error.details.reason_code, 'SCOPE_MAPPING_INVALID')
  const mapped = (await preview(call, 'D:\\stella-old', { scope_mapping: { 'stella-private': 'wechatauto', 'stella-group': 'wechatauto' } })).body.data
  assert.deepEqual(mapped.scopes.filter(row => row.kind).map(row => row.mapping), ['confirmed', 'confirmed'])
  assert.equal(mapped.can_import, true)
  const job = await finish(call, (await commit(call, mapped, 'D:\\stella-old')).body.data.job_id)
  assert.equal(job.status, 'succeeded')
  assert.deepEqual(job.scope_mapping, { 'stella-group': 'wechatauto', 'stella-private': 'wechatauto' })
})

test('四种 blocking：CONFLICT 带 {table,count}、SOURCE_ROLE_EMPTY、NO_IMPORTABLE_SCOPE', async t => {
  const call = await startFixture(t)
  const conflict = (await preview(call, 'D:\\stella-conflict')).body.data
  assert.deepEqual(conflict.blocking, ['CONFLICT'])
  assert.deepEqual(conflict.conflicts, [{ table: 'memories', count: 3 }, { table: 'relationships', count: 1 }])
  assert.equal(conflict.totals.conflict, 4)
  const other = (await preview(call, 'D:\\stella-other-role')).body.data
  assert.deepEqual([other.blocking, other.roles], [['SOURCE_ROLE_EMPTY'], [{ role_id: 'luna', rows: 830 }]])
  const empty = (await preview(call, 'D:\\stella-empty')).body.data
  assert.deepEqual([empty.blocking, empty.scopes, empty.can_import], [['NO_IMPORTABLE_SCOPE'], [], false])
})

test('提交：只回 job_id 和 status；令牌或源目录对不上拒绝；预览只能用一次；已有导入时 409', async t => {
  const call = await startFixture(t)
  const data = (await preview(call, 'D:\\stella')).body.data
  assert.equal((await commit(call, data, 'D:\\stella', { confirm_token: 'x'.repeat(20) })).body.error.details.reason_code, 'PREVIEW_NOT_FOUND')
  assert.equal((await commit(call, data, 'D:\\other')).body.error.details.reason_code, 'SOURCE_CONFIRMATION_MISMATCH')
  const accepted = await commit(call, data, 'D:\\stella')
  assert.equal(accepted.status, 202)
  assert.deepEqual(Object.keys(accepted.body.data).sort(), ['job_id', 'status'])
  assert.match(accepted.body.data.job_id, /^[0-9a-f]{32}$/)
  assert.equal(accepted.body.data.status, 'pending')
  assert.equal((await call(`/v1/data-imports/${accepted.body.data.job_id}`)).body.data.deduplicated_count, null)
  assert.equal((await commit(call, data, 'D:\\stella')).body.error.details.reason_code, 'PREVIEW_NOT_FOUND')
  const busy = await commit(call, (await preview(call, 'D:\\stella')).body.data, 'D:\\stella')
  assert.deepEqual([busy.status, busy.body.error.code, busy.body.error.details.reason_code], [409, 'DATA_IMPORT_IN_PROGRESS', 'IMPORT_RUNNING'])
})

test('job：queued → validating → importing → completed，带 counts、totals、deduplicated_count', async t => {
  const call = await startFixture(t)
  const data = (await preview(call, 'D:\\stella')).body.data
  const jobId = (await commit(call, data, 'D:\\stella')).body.data.job_id
  const done = await finish(call, jobId)
  assert.deepEqual([...new Set(done.seen)], ['queued', 'validating', 'importing', 'completed'])
  assert.deepEqual([done.status, done.rolled_back, done.error, done.rolled_back_at], ['succeeded', false, null, null])
  assert.deepEqual(done.totals, data.totals)
  assert.deepEqual(done.counts.memories, { new: 1184, duplicate: 12, conflict: 0 })
  assert.equal(done.deduplicated_count, 12)
  assert.ok(done.imported_at)
})

test('失败：冲突、源目录改动、进程中断都全量回滚；error 带 reason_code', async t => {
  const call = await startFixture(t)
  const run = async () => finish(call, (await commit(call, (await preview(call, 'D:\\stella')).body.data, 'D:\\stella')).body.data.job_id)
  await call('/__fixture__/data-import?job=conflict')
  let job = await run()
  assert.deepEqual([job.status, job.stage, job.rolled_back], ['failed', 'failed', true])
  assert.deepEqual(job.error, { code: 'DATA_IMPORT_CONFLICT', reason_code: 'ROW_CONFLICT', table: 'memories', count: 2 })
  assert.deepEqual(job.conflicts, [{ table: 'memories', count: 2 }])
  assert.equal(job.deduplicated_count, 0)
  await call('/__fixture__/data-import?job=ok&source_changed=1')
  job = await run()
  assert.equal(job.error.reason_code, 'SOURCE_CHANGED')
  await call('/__fixture__/data-import?job=interrupted&source_changed=0')
  job = await run()
  assert.deepEqual([job.error.reason_code, job.recovered_after_process_restart], ['INTERRUPTED', true])
  assert.equal((await call(`/v1/data-imports/${'0'.repeat(32)}`)).status, 404)
})

test('撤销：成功的导入可撤销一次；失败的或已撤销的返回 JOB_NOT_ROLLBACKABLE', async t => {
  const call = await startFixture(t)
  const jobId = (await commit(call, (await preview(call, 'D:\\stella')).body.data, 'D:\\stella')).body.data.job_id
  await finish(call, jobId)
  const undone = await call(`/v1/data-imports/${jobId}/rollback`, 'POST')
  assert.equal(undone.status, 200)
  assert.deepEqual([undone.body.data.status, undone.body.data.rolled_back], ['succeeded', true])
  assert.ok(undone.body.data.rolled_back_at)
  assert.equal(undone.body.data.deduplicated_count, 12)
  const again = await call(`/v1/data-imports/${jobId}/rollback`, 'POST')
  assert.deepEqual([again.status, again.body.error.details.reason_code], [422, 'JOB_NOT_ROLLBACKABLE'])
  await call('/__fixture__/data-import?job=conflict')
  const failed = (await commit(call, (await preview(call, 'D:\\stella')).body.data, 'D:\\stella')).body.data.job_id
  await finish(call, failed)
  assert.equal((await call(`/v1/data-imports/${failed}/rollback`, 'POST')).body.error.details.reason_code, 'JOB_NOT_ROLLBACKABLE')
  assert.equal((await call(`/v1/data-imports/${'0'.repeat(32)}/rollback`, 'POST')).status, 404)
})
