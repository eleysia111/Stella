/**
 * 角色注册表与切换伴侣（F9）的 fixture 按已验收的 N2 契约返回（docs/N2-ROLE-ISOLATION-AND-SWITCH-CONTRACT.md §7 / §8）。
 * 锁住形状与几条关键语义：启用只在成功后提交 active、回滚失败不伪报运行、并发任务互斥、删除默认保留数据。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))

async function startFixture(t) {
  const child = spawn(process.execPath, [fixturePath], {
    env: { ...process.env, FIXTURE_PORT: '0' },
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
    const response = await fetch(`${base}${path}`, { method, body })
    const type = response.headers.get('content-type') || ''
    return { status: response.status, headers: response.headers, body: type.includes('json') ? await response.json() : await response.arrayBuffer() }
  }
  return call
}

async function waitJob(call, jobId) {
  for (let i = 0; i < 30; i++) {
    const job = (await call(`/v1/system/jobs/${jobId}`)).body.data
    if (job.status === 'succeeded' || job.status === 'failed') return job
    await new Promise(resolve => setTimeout(resolve, 200))
  }
  throw new Error('job did not finish')
}

const statusOf = async (call, id) => (await call('/v1/roles')).body.data.items.find(role => role.role_id === id)?.status

test('注册表：每个状态各一条，字段齐全；blocked 带逐项诊断；retained 不出现在 contexts', async t => {
  const call = await startFixture(t)
  const registry = (await call('/v1/roles?page=1&pageSize=100')).body.data
  assert.equal(registry.active_role_id, 'default')
  assert.deepEqual([...new Set(registry.items.map(role => role.status))].sort(), ['active', 'blocked', 'draft', 'inactive', 'retained'])
  for (const role of registry.items) {
    for (const key of ['role_id', 'name', 'version', 'author', 'description', 'source', 'status', 'editable', 'package_available', 'data_state', 'validation_issues', 'pending_restart']) {
      assert.ok(key in role, `${role.role_id} 缺 ${key}`)
    }
  }
  const blocked = registry.items.find(role => role.status === 'blocked')
  assert.deepEqual(Object.keys(blocked.validation_issues[0]).sort(), ['code', 'column', 'field', 'line', 'message', 'path'])
  const contexts = (await call('/v1/roles/contexts')).body.data
  assert.equal(contexts.active_role_id, 'default')
  assert.equal(contexts.items.some(item => item.role_id === 'old-friend'), false)
  assert.equal(contexts.items.some(item => item.role_id === 'mint'), false)
})

test('待设置 fixture：状态字段、接口白名单、409 错误码与导入后启用', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/system?setup=required')

  const state = (await call('/v1/system/state')).body.data
  assert.equal(state.active_role_id, null)
  assert.equal(state.setup_required, true)
  assert.equal((await call('/v1/roles')).body.data.total, 0)
  assert.equal((await call('/v1/status/health')).status, 200)
  assert.equal((await call('/v1/settings')).status, 200)

  const denied = await call('/v1/roles/example/surfing')
  assert.equal(denied.status, 409)
  assert.equal(denied.body.error.code, 'SETUP_REQUIRED')

  const body = new FormData()
  body.append('file', new Blob(['fixture role card']), 'stella.zip')
  const imported = await call('/v1/roles/import', 'POST', body)
  assert.equal(imported.status, 200)
  const job = await call(`/v1/roles/${imported.body.data.role.role_id}/activate`, 'POST')
  assert.equal(job.status, 202)
  assert.equal((await waitJob(call, job.body.data.job_id)).status, 'succeeded')
  const ready = (await call('/v1/system/state')).body.data
  assert.equal(ready.setup_required, false)
  assert.equal(ready.active_role_id, 'stella')
})

test('启用成功：任务阶段带中文 stage_label，成功后才提交 active，并为从未启用的角色建立空绑定', async t => {
  const call = await startFixture(t)
  const accepted = await call('/v1/roles/mint/activate', 'POST')
  assert.equal(accepted.status, 202)
  assert.ok(accepted.body.data.estimated_seconds > 0)

  const state = (await call('/v1/system/state')).body.data
  assert.equal(state.current_task.kind, 'role_activation')
  assert.ok(state.current_task.stage_label)
  assert.equal(await statusOf(call, 'default'), 'active', '任务未完成前 active 不变')
  // 唯一 lifecycle 锁：切换进行中不能重启、不能再启用
  assert.equal((await call('/v1/system/restart', 'POST')).body.error.code, 'RESTART_IN_PROGRESS')
  assert.equal((await call('/v1/roles/stella/activate', 'POST')).body.error.code, 'RESTART_IN_PROGRESS')

  const job = await waitJob(call, accepted.body.data.job_id)
  assert.equal(job.status, 'succeeded')
  assert.equal(await statusOf(call, 'mint'), 'active')
  assert.equal(await statusOf(call, 'default'), 'inactive')
  const contexts = (await call('/v1/roles/contexts')).body.data
  assert.equal(contexts.active_role_id, 'mint')
  assert.ok(contexts.items.some(item => item.role_id === 'mint'))
  assert.equal((await call('/v1/system/state')).body.data.current_task, null)

  // 重复启用当前角色：no-op 任务，estimated_seconds = 0
  const again = (await call('/v1/roles/mint/activate', 'POST')).body.data
  assert.equal(again.estimated_seconds, 0)
  const noop = (await call(`/v1/system/jobs/${again.job_id}`)).body.data
  assert.equal(noop.stage, 'completed')
  assert.equal(noop.stage_label, '已是当前伴侣')
})

test('启用失败三种结局：回滚成功、排空超时、回滚也失败（后者不伪报任何角色在运行）', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/roles?activate=fail')
  const failed = await waitJob(call, (await call('/v1/roles/stella/activate', 'POST')).body.data.job_id)
  assert.equal(failed.error.code, 'ROLE_SWITCH_FAILED')
  assert.equal(failed.rolled_back, true)
  assert.equal(await statusOf(call, 'default'), 'active')

  await call('/__fixture__/roles?activate=drain_timeout')
  const drained = await waitJob(call, (await call('/v1/roles/stella/activate', 'POST')).body.data.job_id)
  assert.equal(drained.error.code, 'ROLE_SWITCH_DRAIN_TIMEOUT')
  assert.equal(drained.rolled_back, false)
  assert.equal(await statusOf(call, 'default'), 'active')

  await call('/__fixture__/roles?activate=rollback_fail')
  const broken = await waitJob(call, (await call('/v1/roles/stella/activate', 'POST')).body.data.job_id)
  assert.equal(broken.error.code, 'ROLE_SWITCH_ROLLBACK_FAILED')
  assert.equal(broken.rolled_back, false)
  const state = (await call('/v1/system/state')).body.data
  assert.equal(state.active_role_id, null)
  assert.equal(state.onboarding.companion_active, false)
  assert.equal(state.onboarding.role_ready, false)
})

test('启用前的拒绝：草稿、包已删除、校验未通过、渠道不支持暂存', async t => {
  const call = await startFixture(t)
  assert.equal((await call('/v1/roles/star-draft/activate', 'POST')).body.error.code, 'ROLE_DRAFT_CANNOT_ACTIVATE')
  assert.equal((await call('/v1/roles/old-friend/activate', 'POST')).body.error.code, 'ROLE_RETAINED_CANNOT_ACTIVATE')
  const invalid = await call('/v1/roles/broken/activate', 'POST')
  assert.equal(invalid.status, 422)
  assert.equal(invalid.body.error.details.issues[0].path, 'world/world.yaml')

  await call('/__fixture__/roles?capability=blocked')
  const capability = (await call('/v1/system/state')).body.data.role_switch_capability
  assert.equal(capability.supported, false)
  const unsupported = await call('/v1/roles/stella/activate', 'POST')
  assert.equal(unsupported.status, 409)
  assert.equal(unsupported.body.error.code, 'ROLE_SWITCH_UNSUPPORTED')
  assert.equal(unsupported.body.error.details.blocked_channels[0].channel_id, 'wechat-1')
})

test('删除：运行中与内置被拒；默认 preserve 留下 retained；purge 要确认 ID；草稿直接删除', async t => {
  const call = await startFixture(t)
  assert.equal((await call('/v1/roles/default', 'DELETE')).body.error.code, 'ROLE_ACTIVE')
  await call('/__fixture__/roles?activate=ok')
  await waitJob(call, (await call('/v1/roles/stella/activate', 'POST')).body.data.job_id)
  assert.equal((await call('/v1/roles/default', 'DELETE')).body.error.code, 'ROLE_BUNDLED_CANNOT_DELETE')

  const preserved = (await call('/v1/roles/mint', 'DELETE')).body.data
  assert.deepEqual(preserved, { role_id: 'mint', package_deleted: true, data_retained: true, role_id_reserved: true })
  assert.equal(await statusOf(call, 'mint'), 'retained')

  assert.equal((await call('/v1/roles/mint?data_policy=purge&confirm_role_id=wrong', 'DELETE')).body.error.code, 'ROLE_DATA_PURGE_CONFIRMATION_REQUIRED')
  const purged = (await call('/v1/roles/mint?data_policy=purge&confirm_role_id=mint', 'DELETE')).body.data
  assert.equal(purged.data_purged, true)
  assert.equal(await statusOf(call, 'mint'), undefined)

  const draft = (await call('/v1/roles/star-draft?data_policy=purge', 'DELETE')).body.data
  assert.equal(draft.data_retained, false)
  assert.equal(draft.role_id_reserved, false)
})

test('导入：校验失败给逐项诊断；保留 ID 要显式恢复并确认；导出带 Content-Disposition', async t => {
  const call = await startFixture(t)
  const pack = name => {
    const form = new FormData()
    form.append('file', new Blob([new Uint8Array([0x50, 0x4b, 3, 4])]), name)
    return form
  }
  const invalid = await call('/v1/roles/import', 'POST', pack('invalid-role.stella'))
  assert.equal(invalid.status, 422)
  assert.equal(invalid.body.error.code, 'ROLE_PACKAGE_INVALID')
  assert.ok(invalid.body.error.details.issues.some(issue => issue.path === 'persona/rules.yaml' && issue.line === null))

  assert.equal((await call('/v1/roles/import', 'POST', pack('old-friend.stella'))).body.error.code, 'ROLE_ID_RESERVED')
  const wrong = pack('old-friend.stella')
  wrong.append('restore_retained_data', 'true')
  wrong.append('confirm_role_id', 'nope')
  assert.equal((await call('/v1/roles/import', 'POST', wrong)).body.error.code, 'ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED')
  const restore = pack('old-friend.stella')
  restore.append('restore_retained_data', 'true')
  restore.append('confirm_role_id', 'old-friend')
  const restored = (await call('/v1/roles/import', 'POST', restore)).body.data
  assert.equal(restored.status, 'inactive')
  assert.equal(restored.package_restored, true)

  // V1-B3：导入同时接受 .sor 与旧的 .stella
  const imported = (await call('/v1/roles/import', 'POST', pack('sea-breeze.sor'))).body.data
  assert.equal(imported.role.status, 'inactive')
  assert.equal(typeof imported.file_count, 'number')

  const exported = await call('/v1/roles/stella/export')
  assert.equal(exported.status, 200)
  assert.match(exported.headers.get('content-disposition'), /filename\*=UTF-8''/)
  // V1-B3：导出只用 .sor
  assert.match(exported.headers.get('content-disposition'), /filename="stella-1\.2\.0\.sor"/)
})
