/**
 * 控制台（F6）用到的 fixture 端点按返工文档目标契约返回（N5 / R4 / R5 / N1 / N6）。
 * fixture 是前端开发与验收的依据，这里锁住它的形状，避免 fixture 自己漂移。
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
  return async (path, method = 'GET') => {
    const response = await fetch(`${base}${path}`, { method })
    return { status: response.status, body: await response.json() }
  }
}

const OFFSET = /[+-]\d{2}:\d{2}$/

test('系统状态按 N5：三个 preset 的 onboarding 字段，入门完成过后保持 complete', async t => {
  const call = await startFixture(t)

  const consoleState = (await call('/v1/system/state')).body.data
  assert.deepEqual(Object.keys(consoleState).sort(), ['active_role_id', 'current_task', 'data_upgrade', 'last_backup_at', 'onboarding', 'pending_restart', 'role_switch_capability', 'setup_required'])
  assert.equal(consoleState.setup_required, false)
  // D24 §6.1：数据升级的结果；切到 failed 后角色数据接口回 503 DATA_UPGRADE_FAILED
  assert.deepEqual(consoleState.data_upgrade, { state: 'ok', migration: 'd24-person-unified', error_type: null, failed_at: null })
  await call('/__fixture__/system?upgrade=failed')
  assert.equal((await call('/v1/system/state')).body.data.data_upgrade.state, 'failed')
  const blocked = await call('/v1/memory?role_id=default')
  assert.deepEqual([blocked.status, blocked.body.error.code, blocked.body.error.details.reason_code], [503, 'SERVICE_UNAVAILABLE', 'DATA_UPGRADE_FAILED'])
  await call('/__fixture__/system?upgrade=ok')
  assert.equal(consoleState.onboarding.complete, true)
  assert.equal(consoleState.pending_restart.length, 1)
  assert.match(consoleState.pending_restart[0].since, OFFSET)
  assert.match(consoleState.last_backup_at, OFFSET)

  await call('/__fixture__/system?preset=degraded')
  const degraded = (await call('/v1/system/state')).body.data.onboarding
  assert.equal(degraded.complete, true)
  assert.equal(degraded.provider_ready, false)

  await call('/__fixture__/system?preset=onboarding')
  const fresh = (await call('/v1/system/state')).body.data
  assert.equal(fresh.onboarding.complete, false)
  assert.equal(fresh.active_role_id, null)
  // 运行中的伴侣在 contexts 里与系统状态一致
  assert.equal((await call('/v1/roles/contexts')).body.data.active_role_id, null)

  assert.equal((await call('/__fixture__/system?preset=nope')).status, 422)
})

test('重启：202 + job_id，阶段带中文 stage_label，成功后只清除全局待重启条目（N2 §3）；失败带 rolled_back', async t => {
  const call = await startFixture(t)

  const accepted = await call('/v1/system/restart', 'POST')
  assert.equal(accepted.status, 202)
  assert.equal(typeof accepted.body.data.estimated_seconds, 'number')
  const jobPath = `/v1/system/jobs/${accepted.body.data.job_id}`

  const first = (await call(jobPath)).body.data
  assert.ok(['pending', 'running'].includes(first.status))
  assert.ok(first.stage_label)

  let final = first
  for (let i = 0; i < 20 && !['succeeded', 'failed'].includes(final.status); i++) {
    await new Promise(resolve => setTimeout(resolve, 200))
    final = (await call(jobPath)).body.data
  }
  assert.equal(final.status, 'succeeded')
  // 角色人设条目带 role_id，要等角色重新加载成功才清除，重启不清
  assert.deepEqual((await call('/v1/system/state')).body.data.pending_restart.map(item => item.role_id), ['default'])

  await call('/__fixture__/system?preset=console&restart=fail')
  const failing = (await call('/v1/system/restart', 'POST')).body.data
  let failed
  for (let i = 0; i < 20; i++) {
    await new Promise(resolve => setTimeout(resolve, 200))
    failed = (await call(`/v1/system/jobs/${failing.job_id}`)).body.data
    if (failed.status === 'failed') break
  }
  assert.equal(failed.status, 'failed')
  assert.equal(failed.rolled_back, true)
  assert.equal(failed.error.code, 'RESTART_FAILED')
  assert.equal((await call('/v1/system/state')).body.data.pending_restart.length, 1)

  const missing = await call('/v1/system/jobs/job-nope')
  assert.equal(missing.status, 404)
  assert.equal(missing.body.error.code, 'JOB_NOT_FOUND')
})

test('健康按 R4 每项 {status, message, checked_at} 且含 llm；统计按 R5 没有 calls', async t => {
  const call = await startFixture(t, { FIXTURE_SYSTEM: 'degraded' })
  const health = (await call('/v1/status/health')).body.data
  assert.deepEqual(Object.keys(health).sort(), ['api', 'cache', 'database', 'llm', 'network'])
  for (const item of Object.values(health)) {
    assert.ok(['ok', 'warn', 'error', 'offline', 'unknown'].includes(item.status))
    assert.equal(typeof item.message, 'string')
    assert.ok(item.checked_at === null || OFFSET.test(item.checked_at))
  }
  assert.equal(health.llm.status, 'error')

  const stats = (await call('/v1/status/stats')).body.data
  assert.equal('calls' in stats, false)
  assert.equal(typeof stats.roles, 'number')
})

test('供应商按 N1 标出唯一的 active，且不回显密钥；日志按 N6 合并两类并保留一条不合契约的样本', async t => {
  const call = await startFixture(t)
  const providers = (await call('/v1/settings')).body.data.providers
  assert.equal(providers.filter(item => item.active === true).length, 1)
  assert.ok(providers.every(item => item.apiKey === ''))
  const active = providers.find(item => item.active)
  assert.ok(active.selected_model)
  assert.match(active.last_tests.generation.tested_at, OFFSET)

  const logs = (await call('/v1/diagnostics/logs?page=1&pageSize=5')).body.data
  assert.equal(logs.items.length, 5)
  assert.ok(logs.items.some(item => item.stream === 'runtime'))
  assert.ok(logs.items.some(item => item.stream === 'audit'))
  const all = (await call('/v1/diagnostics/logs?page=1&pageSize=100')).body.data.items
  assert.ok(all.some(item => !('occurred_at' in item)))

  // 备份形状以现有后端 routes/backups.py 为准（timestamp），F8 起由设置与诊断区块提供
  const backup = (await call('/v1/config/backup/create', 'POST')).body.data
  assert.match(backup.timestamp, OFFSET)
  assert.equal((await call('/v1/system/state')).body.data.last_backup_at, backup.timestamp)
})
