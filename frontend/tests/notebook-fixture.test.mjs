/**
 * 角色笔记本（F-V4）fixture 按 docs/V1-B4-ROLE-NOTEBOOK-CONTRACT.md 第二稿返回。
 * 锁住前端依赖的形状与语义：GET 空态、版本冲突、四种 AI 模式的参数校验与 done 字段、
 * 反向整理采纳、应用的 202 重试 / 重放 / 异请求冲突、章级问题、converted/preserved。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))
const CHAPTERS = ['identity', 'personality_history', 'speaking_style', 'home_world', 'customs_festivals', 'daily_life', 'relationships']
const VERSION = /^sha256:[0-9a-f]{64}$/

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
  const base = `http://127.0.0.1:${port}`
  return async (path, method = 'GET', body) => {
    const response = await fetch(`${base}${path}`, {
      method,
      body: body === undefined ? undefined : JSON.stringify(body),
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' }
    })
    const type = response.headers.get('content-type') || ''
    return { status: response.status, body: type.includes('json') ? await response.json() : await response.text() }
  }
}

const chaptersWith = patch => ({ ...Object.fromEntries(CHAPTERS.map(id => [id, ''])), ...patch })
const versions = view => ({ notebook_version: view.notebook_version, source_revision: view.source_revision })
const OPERATION = '5c6c2bce-fb51-4f76-b508-d7644a888e90'

test('GET：没有笔记是 exists:false、absent、七章空串；chapter_definitions 来自服务端', async t => {
  const call = await startFixture(t)
  const view = (await call('/v1/roles/stella/notebook')).body.data
  assert.deepEqual(Object.keys(view).sort(), ['chapter_definitions', 'chapters', 'exists', 'last_application', 'notebook_version', 'out_of_sync', 'source_revision', 'unapplied_changes'])
  assert.equal(view.exists, false)
  assert.equal(view.notebook_version, 'absent')
  assert.match(view.source_revision, VERSION)
  assert.deepEqual(Object.keys(view.chapters), CHAPTERS)
  assert.deepEqual(view.chapter_definitions.map(item => item.id), CHAPTERS)
  const identity = view.chapter_definitions[0]
  assert.deepEqual(Object.keys(identity).sort(), ['allowed_issue_codes', 'id', 'prompt_version', 'questions', 'required', 'title'])
  assert.equal(identity.required, true)
  assert.deepEqual(identity.questions.map(q => q.id), ['identity.q1', 'identity.q2', 'identity.q3'])
  assert.ok(view.chapter_definitions.find(item => item.id === 'daily_life').time_support.terms.length > 0)
  assert.equal((await call('/v1/roles/no-such/notebook')).body.error.code, 'ROLE_NOT_FOUND')
})

test('PUT：保存只存笔记；旧版本 409 NOTEBOOK_VERSION_CONFLICT；同内容 unchanged', async t => {
  const call = await startFixture(t)
  const view = (await call('/v1/roles/stella/notebook')).body.data
  const chapters = chaptersWith({ identity: '星见，图书管理员。' })
  const saved = (await call('/v1/roles/stella/notebook', 'PUT', { ...versions(view), chapters })).body.data
  assert.equal(saved.saved, true)
  assert.equal(saved.runtime_files_changed, false)
  assert.equal(saved.exists, true)
  assert.match(saved.notebook_version, VERSION)
  assert.equal(saved.unapplied_changes, true)
  const stale = await call('/v1/roles/stella/notebook', 'PUT', { ...versions(view), chapters })
  assert.equal(stale.status, 409)
  assert.equal(stale.body.error.code, 'NOTEBOOK_VERSION_CONFLICT')
  const again = (await call('/v1/roles/stella/notebook', 'PUT', { ...versions(saved), chapters })).body.data
  assert.equal(again.unchanged, true)
  const bad = await call('/v1/roles/stella/notebook', 'PUT', { ...versions(saved), chapters: { identity: 'x' } })
  assert.equal(bad.body.error.code, 'NOTEBOOK_INVALID')
})

test('AI：四种模式的参数组合在生成前校验；done 带章节、模式、修补码与两种版本', async t => {
  const call = await startFixture(t)
  const view = (await call('/v1/roles/stella/notebook')).body.data
  const base = { target_field: 'notebook.daily_life', role_id: 'stella', role_name: 'Stella', ...versions(view), existing_text: '晚一点去散步', stream: false }
  const fix = (await call('/v1/roles/studio/ai-complete', 'POST', { ...base, mode: 'fix_issues', issue_codes: ['TIME_AMBIGUOUS'] })).body.data
  assert.equal(fix.chapter_id, 'daily_life')
  assert.equal(fix.mode, 'fix_issues')
  assert.deepEqual(fix.issue_codes, ['TIME_AMBIGUOUS'])
  assert.equal(fix.saved, false)
  assert.equal(fix.prompt_version, 'notebook-v1')
  assert.equal(fix.notebook_version, view.notebook_version)

  const answered = (await call('/v1/roles/studio/ai-complete', 'POST', { ...base, mode: 'answer_questions', answers: [{ question_id: 'daily_life.q1', answer: '七点起床。' }] })).body.data
  assert.match(answered.candidate_text, /七点起床/)
  assert.deepEqual(answered.issue_codes, [])

  // role_name 是 ai-complete 的既有必填参数（后端 RoleAIComplete），笔记本 target 也不例外
  const { role_name: _omitted, ...withoutName } = base
  for (const bad of [
    { ...withoutName, mode: 'polish' },
    { ...base, role_name: '  ', mode: 'polish' },
    { ...base, mode: 'nope' },
    { ...base, mode: 'fix_issues', issue_codes: [] },
    { ...base, mode: 'polish', issue_codes: ['TIME_AMBIGUOUS'] },
    { ...base, mode: 'fix_issues', issue_codes: ['IDENTITY_REQUIRED'] },
    { ...base, mode: 'expand', answers: [{ question_id: 'daily_life.q1', answer: 'x' }] },
    { ...base, mode: 'answer_questions', answers: [{ question_id: 'identity.q1', answer: 'x' }] }
  ]) {
    assert.equal((await call('/v1/roles/studio/ai-complete', 'POST', bad)).body.error.code, 'INVALID_INPUT', JSON.stringify(bad))
  }
  const stale = await call('/v1/roles/studio/ai-complete', 'POST', { ...base, mode: 'polish', notebook_version: `sha256:${'0'.repeat(64)}` })
  assert.equal(stale.body.error.code, 'NOTEBOOK_VERSION_CONFLICT')
})

test('反向整理：只给候选不保存；采纳后保存且 unapplied_changes=false；token 单次使用', async t => {
  const call = await startFixture(t)
  const view = (await call('/v1/roles/default/notebook')).body.data
  const reverse = (await call('/v1/roles/default/notebook/reverse', 'POST', versions(view))).body.data
  assert.equal(reverse.saved, false)
  assert.deepEqual(Object.keys(reverse.candidate_chapters), CHAPTERS)
  assert.equal((await call('/v1/roles/default/notebook')).body.data.exists, false)
  const accepted = (await call('/v1/roles/default/notebook/accept-reverse', 'POST', { candidate_token: reverse.candidate_token, ...versions(view), chapters: reverse.candidate_chapters })).body.data
  assert.equal(accepted.exists, true)
  assert.equal(accepted.unapplied_changes, false)
  const reused = await call('/v1/roles/default/notebook/accept-reverse', 'POST', { candidate_token: reverse.candidate_token, ...versions(accepted), chapters: reverse.candidate_chapters })
  assert.equal(reused.body.error.code, 'NOTEBOOK_CANDIDATE_USED')
  const unknown = await call('/v1/roles/default/notebook/accept-reverse', 'POST', { candidate_token: 'x', ...versions(accepted), chapters: reverse.candidate_chapters })
  assert.equal(unknown.status, 410)
})

test('应用：首次 202，同 ID 同请求重试得到结果；再重放 replayed；异请求 409', async t => {
  const call = await startFixture(t)
  let view = (await call('/v1/roles/stella/notebook')).body.data
  view = (await call('/v1/roles/stella/notebook', 'PUT', { ...versions(view), chapters: chaptersWith({ identity: '星见。', speaking_style: '说话慢条斯理。' }) })).body.data
  const request = { ...versions(view), operation_id: OPERATION, clear_chapter_ids: [] }
  const pending = await call('/v1/roles/stella/notebook/apply', 'POST', request)
  assert.equal(pending.status, 202)
  assert.deepEqual(pending.body.data, { status: 'in_progress', operation_id: OPERATION, replayed: false, retry_after_ms: 1000 })
  const done = await call('/v1/roles/stella/notebook/apply', 'POST', request)
  assert.equal(done.status, 200)
  assert.equal(done.body.data.status, 'completed')
  assert.equal(done.body.data.runtime_applied, false)
  const { converted_chapters: converted, preserved_chapters: preserved } = done.body.data
  assert.deepEqual([...converted, ...preserved].sort(), [...CHAPTERS].sort())
  assert.ok(converted.includes('identity') && converted.includes('speaking_style'))
  assert.equal((await call('/v1/roles/stella/notebook/apply', 'POST', request)).body.data.replayed, true)
  const conflict = await call('/v1/roles/stella/notebook/apply', 'POST', { ...request, clear_chapter_ids: ['home_world'] })
  assert.equal(conflict.body.error.code, 'NOTEBOOK_OPERATION_CONFLICT')
  const after = (await call('/v1/roles/stella/notebook')).body.data
  assert.equal(after.unapplied_changes, false)
  assert.equal(after.out_of_sync, false)
})

test('应用失败：章级 issues；白羽改身份是 SOURCE_SECTION_UNMAPPABLE；模糊时间是 TIME_AMBIGUOUS', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/notebook?apply=sync')
  let view = (await call('/v1/roles/default/notebook')).body.data
  view = (await call('/v1/roles/default/notebook', 'PUT', { ...versions(view), chapters: chaptersWith({ identity: '白羽，住在岛上。', daily_life: '晚一点去防波堤。' }) })).body.data
  const failed = await call('/v1/roles/default/notebook/apply', 'POST', { ...versions(view), operation_id: OPERATION, clear_chapter_ids: [] })
  assert.equal(failed.status, 422)
  assert.equal(failed.body.error.code, 'NOTEBOOK_VALIDATION_FAILED')
  const codes = failed.body.error.details.issues.map(item => `${item.chapter_id}:${item.code}`)
  assert.deepEqual(codes.sort(), ['daily_life:TIME_AMBIGUOUS', 'identity:SOURCE_SECTION_UNMAPPABLE'])
  assert.equal(failed.body.error.details.operation_id, OPERATION)
  // 失败不推进基准
  assert.equal((await call('/v1/roles/default/notebook')).body.data.unapplied_changes, true)
})

test('高级编辑改了文件：out_of_sync=true，应用 409 NOTEBOOK_SOURCE_CHANGED', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/notebook?apply=sync')
  let view = (await call('/v1/roles/stella/notebook')).body.data
  view = (await call('/v1/roles/stella/notebook', 'PUT', { ...versions(view), chapters: chaptersWith({ identity: '星见。' }) })).body.data
  const style = (await call('/v1/roles/stella/speaking-style')).body.data
  await call('/v1/roles/stella/speaking-style/update', 'POST', { content: 'rules: |\n  改过了。\n', version: style.version })
  const now = (await call('/v1/roles/stella/notebook')).body.data
  assert.equal(now.out_of_sync, true)
  const apply = await call('/v1/roles/stella/notebook/apply', 'POST', { ...versions(now), operation_id: OPERATION, clear_chapter_ids: [] })
  assert.equal(apply.body.error.code, 'NOTEBOOK_SOURCE_CHANGED')
})
