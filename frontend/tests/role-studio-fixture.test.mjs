/**
 * 角色工作室与新建向导（F10 / F11）的 fixture 按 docs/ROLE-STUDIO-API-CONTRACT.md 返回
 * （后端分支 codex/backend-wave4-drafts-ai，R9 / N4 / R12 / N3 / R11）。锁住形状与几条关键语义。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))
const OFFSET = /\+08:00$/
const VERSION = /^sha256:[0-9a-f]{64}$/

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
    const json = body !== undefined && !(body instanceof FormData)
    const response = await fetch(`${base}${path}`, {
      method,
      body: json ? JSON.stringify(body) : body,
      headers: json ? { 'Content-Type': 'application/json' } : undefined
    })
    const type = response.headers.get('content-type') || ''
    return {
      status: response.status,
      headers: response.headers,
      body: type.includes('json') ? await response.json() : type.includes('event-stream') ? await response.text() : await response.arrayBuffer()
    }
  }
  return call
}

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4])
function imageForm(type, mime = 'image/png', bytes = PNG) {
  const form = new FormData()
  form.append('type', type)
  form.append('file', new Blob([bytes], { type: mime }), 'a.png')
  return form
}

test('人设（R9）：纯文本 + sha256 版本；校验返回 200 valid:false；保存拒绝同样输入为 422 并带 issues', async t => {
  const call = await startFixture(t)
  const persona = (await call('/v1/roles/stella/persona')).body.data
  assert.deepEqual(Object.keys(persona).sort(), ['last_modified', 'text', 'version'])
  assert.match(persona.version, VERSION)
  assert.match(persona.last_modified, OFFSET)

  const invalid = await call('/v1/roles/stella/persona/validate', 'POST', { text: '   ', version: persona.version })
  assert.equal(invalid.status, 200)
  assert.equal(invalid.body.data.valid, false)
  assert.deepEqual(Object.keys(invalid.body.data.errors[0]).sort(), ['code', 'column', 'file', 'line', 'message', 'severity'])
  assert.equal(invalid.body.data.errors[0].code, 'PERSONA_EMPTY')

  const rejected = await call('/v1/roles/stella/persona/update', 'POST', { text: '', version: persona.version })
  assert.equal(rejected.status, 422)
  assert.equal(rejected.body.error.code, 'INVALID_INPUT')
  assert.equal(rejected.body.error.details.issues[0].code, 'PERSONA_EMPTY')

  const saved = (await call('/v1/roles/stella/persona/update', 'POST', { text: '新的人设', version: persona.version })).body.data
  assert.equal(saved.applied, false)
  assert.equal(saved.requires_restart, true)
  assert.match(saved.pending_revision, /^[0-9a-f]{32}$/)
  assert.notEqual(saved.version, persona.version)

  // 旧版本再保存：409，文件不变
  const stale = await call('/v1/roles/stella/persona/update', 'POST', { text: '覆盖', version: persona.version })
  assert.equal(stale.status, 409)
  assert.equal(stale.body.error.code, 'CONFLICT')
  assert.equal((await call('/v1/roles/stella/persona')).body.data.text, '新的人设')

  // 相同内容重复保存：unchanged，不生成新的 pending revision
  const again = (await call('/v1/roles/stella/persona/update', 'POST', { text: '新的人设', version: saved.version })).body.data
  assert.equal(again.unchanged, true)
  assert.equal('pending_revision' in again, false)

  assert.equal((await call('/v1/roles/nobody/persona')).body.error.code, 'ROLE_NOT_FOUND')
  assert.equal((await call('/v1/roles/old-friend/persona')).status, 409)
})

test('说话方式（N4）：YAML 语法错误带 1 起始行列；未知字段与缺 rules 各有固定 code；保存登记角色待重启', async t => {
  const call = await startFixture(t)
  const style = (await call('/v1/roles/default/speaking-style')).body.data
  assert.deepEqual(Object.keys(style).sort(), ['content', 'last_modified', 'version'])

  const check = async content => (await call('/v1/roles/default/speaking-style/validate', 'POST', { content, version: style.version })).body.data
  const syntax = await check('rules: |\n  好\n这一行没有冒号\n')
  assert.equal(syntax.errors[0].code, 'SPEAKING_STYLE_YAML_INVALID')
  assert.equal(syntax.errors[0].line, 3)
  assert.equal(syntax.errors[0].column, 1)
  assert.equal(syntax.errors[0].file, 'persona/rules.yaml')
  assert.equal((await check('tone: 冷淡\nrules: 简短\n')).errors[0].code, 'SPEAKING_STYLE_FIELD_UNKNOWN')
  assert.equal((await check('rules:\n')).errors[0].code, 'SPEAKING_STYLE_RULES_REQUIRED')
  assert.equal((await check('rules: 简短自然\n')).valid, true)

  await call('/v1/roles/default/speaking-style/update', 'POST', { content: 'rules: 简短自然\n', version: style.version })
  const pending = (await call('/v1/system/state')).body.data.pending_restart
  assert.ok(pending.some(item => item.role_id === 'default' && item.kind === 'speaking_style'))
  const role = (await call('/v1/roles/default')).body.data
  assert.equal(role.pending_restart, true)

  // 模拟文件在别处被改：下一次保存 409，重新读取能看到别处的改动
  await call('/__fixture__/studio?conflict=1')
  const latest = (await call('/v1/roles/default/speaking-style')).body.data
  const conflict = await call('/v1/roles/default/speaking-style/update', 'POST', { content: 'rules: 我的改动\n', version: latest.version })
  assert.equal(conflict.status, 409)
  assert.match((await call('/v1/roles/default/speaking-style')).body.data.content, /在别处加上/)
})

test('世界文件：清单挂在角色详情；没有版本字段；只读写包里已有的文件；严格校验给统计', async t => {
  const call = await startFixture(t)
  const bundled = (await call('/v1/roles/default')).body.data
  assert.deepEqual(bundled.world_files, ['world', 'activities', 'festivals', 'culture_festival', 'mates'])
  assert.deepEqual((await call('/v1/roles/mint')).body.data.world_files, ['schedule', 'places'])

  const file = (await call('/v1/roles/default/world/activities')).body.data
  assert.deepEqual(Object.keys(file).sort(), ['content', 'file_name', 'last_modified', 'role_id'])
  assert.equal((await call('/v1/roles/default/world/schedule')).status, 404)

  const bad = (await call('/v1/roles/default/world/activities/validate', 'POST', { content: 'activities:\n\t- id: x\n' })).body.data
  assert.equal(bad.errors[0].code, 'WORLD_YAML_INVALID')
  assert.equal(bad.errors[0].line, 2)
  assert.equal(bad.errors[0].file, 'world/activities.yaml')
  assert.equal((await call('/v1/roles/default/world/activities/update', 'POST', { content: '没有冒号' })).status, 422)

  const saved = (await call('/v1/roles/default/world/activities/update', 'POST', { content: 'activities:\n  - id: walk\n' })).body.data
  assert.equal(saved.applied, false)
  assert.equal(saved.requires_restart, true)

  const strict = (await call('/v1/roles/default/world/validate-strict', 'POST')).body.data
  assert.equal(strict.valid, true)
  assert.deepEqual(Object.keys(strict.statistics).sort(), ['activities', 'festivals', 'places'])
  assert.equal(strict.statistics.activities, 1)

  // 作息缺 slot_definition：语义错误，无法定位时 line 为 null
  const schedule = (await call('/v1/roles/mint/world/schedule/validate', 'POST', { content: 'timezone_name: Asia/Shanghai\n' })).body.data
  assert.equal(schedule.valid, false)
  assert.equal(schedule.errors[0].line, null)
})

test('素材（R12）：上传 201 带 updated_at；读取带 ETag 且支持 304；删除恢复默认；类型与大小有各自的错误码', async t => {
  const call = await startFixture(t)
  const uploaded = await call('/v1/roles/stella/assets/upload', 'POST', imageForm('illustration'))
  assert.equal(uploaded.status, 201)
  assert.deepEqual(Object.keys(uploaded.body.data).sort(), ['content_type', 'role_id', 'type', 'updated_at', 'url'])
  assert.match(uploaded.body.data.updated_at, OFFSET)
  assert.equal((await call('/v1/roles/stella')).body.data.assets.illustration.updated_at, uploaded.body.data.updated_at)

  const image = await call('/v1/roles/stella/assets/illustration')
  assert.equal(image.status, 200)
  assert.equal(image.headers.get('content-type'), 'image/png')
  assert.deepEqual(new Uint8Array(image.body), PNG)
  const etag = image.headers.get('etag')
  const base = image.headers
  assert.ok(etag && base.get('cache-control') === 'no-cache')

  const removed = (await call('/v1/roles/stella/assets/illustration', 'DELETE')).body.data
  assert.equal(removed.restored_default, true)
  assert.equal(removed.default_available, false)
  assert.equal((await call('/v1/roles/stella/assets/illustration')).status, 404)
  assert.equal((await call('/v1/roles/default/assets/avatar', 'DELETE')).body.data.default_available, true)

  assert.equal((await call('/v1/roles/stella/assets/upload', 'POST', imageForm('avatar', 'image/gif'))).body.error.code, 'UNSUPPORTED_MEDIA_TYPE')
  const big = await call('/v1/roles/stella/assets/upload', 'POST', imageForm('avatar', 'image/png', new Uint8Array(2 * 1024 * 1024 + 1)))
  assert.equal(big.status, 413)
  assert.equal((await call('/v1/roles/old-friend/assets/upload', 'POST', imageForm('avatar'))).body.error.code, 'ROLE_NOT_FOUND')
})

test('草稿（N3）：ID 预检给原因与建议；创建为 draft；逐步保存；缺人设与头像时 finalize 列出缺项；补齐后变 inactive', async t => {
  const call = await startFixture(t)
  assert.deepEqual((await call('/v1/roles/validate-id?role_id=star-viewer')).body.data, { valid: true })
  const taken = (await call('/v1/roles/validate-id?role_id=stella')).body.data
  assert.equal(taken.valid, false)
  assert.equal(taken.suggestion, 'stella-2')
  assert.equal((await call('/v1/roles/validate-id?role_id=Bad%20ID')).body.data.valid, false)
  assert.match((await call('/v1/roles/validate-id?role_id=old-friend')).body.data.reason, /保留/)

  const created = await call('/v1/roles', 'POST', { name: '星见二号', role_id: 'star-viewer', description: '天文台学姐', author: '作者' })
  assert.equal(created.status, 201)
  assert.equal(created.body.data.status, 'draft')
  assert.equal(created.body.data.source, 'created')
  assert.deepEqual(created.body.data.assets, { avatar: null, illustration: null })
  assert.equal((await call('/v1/roles', 'POST', { name: 'x', role_id: 'star-viewer' })).body.error.code, 'ROLE_ID_CONFLICT')
  assert.equal((await call('/v1/roles', 'POST', { name: 'x', role_id: 'old-friend' })).body.error.code, 'ROLE_ID_RESERVED')

  // 草稿的人设为空、其余是中性骨架
  const persona = (await call('/v1/roles/star-viewer/persona')).body.data
  assert.equal(persona.text, '')
  assert.equal(persona.last_modified, null)
  assert.match((await call('/v1/roles/star-viewer/speaking-style')).body.data.content, /^rules:/)
  assert.match((await call('/v1/roles/star-viewer/world/schedule')).body.data.content, /slot_definition/)
  assert.equal((await call('/v1/roles/star-viewer/activate', 'POST')).body.error.code, 'ROLE_DRAFT_CANNOT_ACTIVATE')
  assert.equal((await call('/v1/roles/star-viewer/export')).body.error.code, 'ROLE_DRAFT_CANNOT_EXPORT')

  const incomplete = await call('/v1/roles/star-viewer/finalize', 'POST')
  assert.equal(incomplete.status, 422)
  assert.equal(incomplete.body.error.code, 'ROLE_PACKAGE_INVALID')
  assert.deepEqual(incomplete.body.error.details.issues.map(item => item.code).sort(), ['PACKAGE_REQUIRED_FILE_MISSING', 'PERSONA_EMPTY'])
  assert.equal((await call('/v1/roles/star-viewer')).body.data.status, 'draft')

  await call('/v1/roles/star-viewer/persona/update', 'POST', { text: '你是星见二号。', version: persona.version })
  await call('/v1/roles/star-viewer/assets/upload', 'POST', imageForm('avatar'))
  const finalized = await call('/v1/roles/star-viewer/finalize', 'POST')
  assert.equal(finalized.status, 200)
  assert.equal(finalized.body.data.status, 'inactive')
  assert.equal((await call('/v1/roles/star-viewer/finalize', 'POST')).status, 409)
  assert.equal((await call('/v1/roles/stella/finalize', 'POST')).body.error.code, 'CONFLICT')
})

function parseSse(text) {
  return text.split('\n\n').filter(Boolean).map(block => {
    const event = /^event: (.+)$/m.exec(block)?.[1]
    const data = /^data: (.+)$/m.exec(block)?.[1]
    return { event, data: data ? JSON.parse(data) : null }
  })
}

test('AI 候选（R11）：流式 delta 拼起来等于 done 的候选；done 带实际供应商与模型；结构化目标能通过对应校验', async t => {
  const call = await startFixture(t)
  const request = { role_name: '星见', brief_description: '天文台学姐', target_field: 'speaking_style', stream: true }
  const stream = await call('/v1/roles/studio/ai-complete', 'POST', request)
  assert.match(stream.headers.get('content-type'), /text\/event-stream/)
  const events = parseSse(stream.body)
  const done = events.at(-1)
  assert.equal(done.event, 'done')
  assert.deepEqual(Object.keys(done.data).sort(), ['candidate_text', 'model', 'provider_id', 'saved', 'source', 'target_field'])
  assert.equal(done.data.saved, false)
  assert.equal(events.filter(item => item.event === 'delta').map(item => item.data.text).join(''), done.data.candidate_text)

  const style = (await call('/v1/roles/stella/speaking-style')).body.data
  const valid = await call('/v1/roles/stella/speaking-style/validate', 'POST', { content: done.data.candidate_text, version: style.version })
  assert.equal(valid.body.data.valid, true)

  const plain = await call('/v1/roles/studio/ai-complete', 'POST', { role_name: '星见', target_field: 'world_schedule' })
  assert.equal(plain.body.data.target_field, 'schedule', '旧目标别名规范化为新名称')
  const schedule = await call('/v1/roles/mint/world/schedule/validate', 'POST', { content: plain.body.data.candidate_text })
  assert.equal(schedule.body.data.valid, true)

  assert.equal((await call('/v1/roles/studio/ai-complete', 'POST', { role_name: '' })).status, 422)
  assert.equal((await call('/v1/roles/studio/ai-complete', 'POST', { role_name: 'x', role_id: 'nobody' })).body.error.code, 'ROLE_NOT_FOUND')
})

test('AI 候选的失败：没有模型时流式也返回普通 JSON 503；校验失败以 error 事件结束且不发 done；中断时没有终态事件', async t => {
  const call = await startFixture(t)
  const request = { role_name: '星见', target_field: 'speaking_style', stream: true }

  await call('/__fixture__/studio?ai=no_provider')
  const none = await call('/v1/roles/studio/ai-complete', 'POST', request)
  assert.equal(none.status, 503)
  assert.equal(none.body.error.code, 'NO_ACTIVE_PROVIDER')

  await call('/__fixture__/studio?ai=upstream_401')
  const upstream = await call('/v1/roles/studio/ai-complete', 'POST', request)
  assert.equal(upstream.status, 502)
  assert.equal(upstream.body.error.details.upstream_status, 401)

  await call('/__fixture__/studio?ai=invalid')
  const invalid = parseSse((await call('/v1/roles/studio/ai-complete', 'POST', request)).body)
  assert.equal(invalid.at(-1).event, 'error')
  assert.equal(invalid.at(-1).data.error.code, 'AI_OUTPUT_INVALID')
  assert.equal(invalid.at(-1).data.error.details.issues[0].line, 2)
  assert.equal(invalid.some(item => item.event === 'done'), false)
  assert.equal((await call('/v1/roles/studio/ai-complete', 'POST', { ...request, stream: false })).status, 422)

  await call('/__fixture__/studio?ai=interrupt')
  const cut = parseSse((await call('/v1/roles/studio/ai-complete', 'POST', request)).body)
  assert.ok(cut.length > 0)
  assert.ok(cut.every(item => item.event === 'delta'))
})

test('G40（K66）：角色详情带 voice_schema；预览不保存、确认后变第 2 版；过期、版本变化、已升级各有错误码', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/studio?reset=1')
  assert.equal((await call('/v1/roles/default')).body.data.voice_schema, null, '内置角色没有升级入口')
  assert.equal((await call('/v1/roles/star-draft')).body.data.voice_schema, null)
  assert.equal((await call('/v1/roles/stella')).body.data.voice_schema, 1)

  const revision = (await call('/v1/roles/stella/notebook')).body.data.source_revision
  const stale = await call('/v1/roles/stella/voice-upgrade/preview', 'POST', { source_revision: 'sha256:old' })
  assert.equal(stale.body.error.code, 'NOTEBOOK_SOURCE_CHANGED')

  const preview = (await call('/v1/roles/stella/voice-upgrade/preview', 'POST', { source_revision: revision })).body.data
  assert.equal(preview.expires_in_seconds, 600)
  assert.equal(preview.saved, false)
  assert.deepEqual(Object.keys(preview.preview.new.voice.limits), ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance'])
  assert.equal(preview.preview.new.prompt_opener_replaced, true)
  assert.equal((await call('/v1/roles/stella')).body.data.voice_schema, 1, '预览不改角色')

  await call('/__fixture__/studio?voiceexpire=1')
  const expired = await call('/v1/roles/stella/voice-upgrade/confirm', 'POST', { source_revision: revision, preview_token: preview.preview_token })
  assert.equal(expired.body.error.code, 'ROLE_VOICE_UPGRADE_PREVIEW_EXPIRED')

  const again = (await call('/v1/roles/stella/voice-upgrade/preview', 'POST', { source_revision: revision })).body.data
  const done = (await call('/v1/roles/stella/voice-upgrade/confirm', 'POST', { source_revision: revision, preview_token: again.preview_token })).body.data
  assert.equal(done.upgraded, true)
  assert.match(done.backup_path, /role-voice-v2.+\.zip$/)
  assert.equal(done.requires_restart, false, '没在运行的角色不用重新加载')
  assert.equal((await call('/v1/roles/stella')).body.data.voice_schema, 2)
  assert.notEqual((await call('/v1/roles/stella/notebook')).body.data.source_revision, revision, '说话方式文件变了')
  const used = await call('/v1/roles/stella/voice-upgrade/preview', 'POST', { source_revision: done.source_revision })
  assert.equal(used.body.error.code, 'ROLE_VOICE_UPGRADE_NOT_ELIGIBLE')
})
