/**
 * 角色生成链（v1.1 G2）fixture 按 docs/B5-ROLE-GENERATION-CONTRACT.md 第二稿与 V1.1-PLAN §4.2 D5 返回。
 * 锁住前端依赖的形状与语义：会话与资格、生成的 202 重试、最近 3 个候选、下游 stale 与保持原样、
 * 依赖与版本冲突、身边的人只收用户写的、活动文案与时段、组装预览与写包。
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
const base = '/v1/roles/star-draft/generation'

/** 生成一次候选：第一次 202 in_progress，同 operation 重发才出结果 */
async function draw(call, step, dependsOn) {
  const body = { operation_id: uuid(), depends_on: dependsOn }
  const first = await call(`${base}/steps/${step}/generate`, 'POST', body)
  assert.equal(first.status, 202)
  assert.equal(first.body.data.status, 'in_progress')
  const done = await call(`${base}/steps/${step}/generate`, 'POST', body)
  assert.equal(done.status, 200)
  return done.body.data
}

async function create(call) {
  const created = await call(base, 'POST', { operation_id: uuid(), source_kind: 'text', text: '住在海边小镇、开旧书店的女孩' })
  assert.equal(created.status, 201)
  return created.body.data
}

const stepOf = (session, name) => session.steps.find(item => item.step === name)

async function acceptLatest(call, name) {
  const session = (await call(base)).body.data
  const step = stepOf(session, name)
  const candidate = await draw(call, name, step.required_depends_on)
  const accepted = await call(`${base}/steps/${name}/accept`, 'POST', { operation_id: uuid(), expected_revision: step.revision, candidate_id: candidate.candidate_id })
  assert.equal(accepted.status, 200, JSON.stringify(accepted.body))
  return accepted.body.data
}

test('会话：内置角色不能进入；没有会话 404；创建后九步，第一步 ready，其余等依赖', async t => {
  const call = await startFixture(t)
  assert.equal((await call('/v1/roles/default/generation')).body.error.code, 'GENERATION_ROLE_NOT_ELIGIBLE')
  assert.equal((await call(base)).body.error.code, 'GENERATION_SESSION_NOT_FOUND')
  const session = await create(call)
  assert.deepEqual(session.steps.map(item => item.step), ['appearance', 'personality', 'history', 'speaking_style', 'tone', 'places', 'rhythm', 'festivals', 'people'])
  assert.deepEqual(stepOf(session, 'appearance').actions, ['generate', 'accept'])
  assert.equal(stepOf(session, 'personality').ready, false)
  assert.deepEqual(session.steps.filter(item => item.optional).map(item => item.step), ['festivals', 'people'])
  assert.equal((await call(base, 'POST', { operation_id: uuid(), source_kind: 'text', text: 'x' })).body.error.code, 'GENERATION_SESSION_EXISTS')
  assert.equal((await call('/v1/roles/mint/generation', 'POST', { operation_id: uuid(), source_kind: 'keywords', text: 'x' })).status, 422)
})

test('D5：再抽一次保留最近 3 个候选，新的在前；采纳的不计入', async t => {
  const call = await startFixture(t)
  await create(call)
  const ids = []
  for (let i = 0; i < 4; i += 1) ids.push((await draw(call, 'appearance', {})).candidate_id)
  const step = stepOf((await call(base)).body.data, 'appearance')
  assert.deepEqual(step.candidates.map(item => item.candidate_id), ids.slice(1).reverse())
  assert.equal(step.candidate.candidate_id, ids[3])
  assert.equal(step.candidates[0].saved, false)
  const accepted = await call(`${base}/steps/appearance/accept`, 'POST', { operation_id: uuid(), expected_revision: 0, candidate_id: ids[2] })
  assert.equal(accepted.body.data.origin, 'llm')
  assert.deepEqual(stepOf(accepted.body.data, 'appearance').candidates.map(item => item.candidate_id), [ids[3], ids[1]])
})

test('下游失效：重新采纳上游，依赖它的已采纳步骤变 stale；保持原样后恢复；有 stale 不能组装', async t => {
  const call = await startFixture(t)
  await create(call)
  for (const name of ['appearance', 'personality', 'history', 'speaking_style']) await acceptLatest(call, name)
  const again = await acceptLatest(call, 'personality')
  assert.deepEqual(again.stale_steps, ['history', 'speaking_style'])
  assert.equal(again.can_assemble, false)
  const assembled = await call(`${base}/assemble`, 'POST', {})
  assert.equal(assembled.status, 409)
  assert.equal(assembled.body.error.code, 'GENERATION_STEP_STALE')
  assert.deepEqual(assembled.body.error.details.issues.map(item => item.step), ['history', 'speaking_style'])
  const history = stepOf(again, 'history')
  assert.ok(history.actions.includes('keep'))
  const kept = (await call(`${base}/steps/history/keep`, 'POST', { operation_id: uuid(), expected_revision: history.revision })).body.data
  assert.equal(stepOf(kept, 'history').status, 'accepted')
  assert.equal(stepOf(kept, 'speaking_style').status, 'stale')
})

test('冲突：依赖没采纳 409 STEP_NOT_READY；旧依赖 409 INPUT_CONFLICT；revision 不对 409；自己写的 origin=user', async t => {
  const call = await startFixture(t)
  await create(call)
  assert.equal((await call(`${base}/steps/personality/generate`, 'POST', { operation_id: uuid(), depends_on: {} })).body.error.code, 'GENERATION_STEP_NOT_READY')
  await acceptLatest(call, 'appearance')
  assert.equal((await call(`${base}/steps/personality/generate`, 'POST', { operation_id: uuid(), depends_on: { appearance: 9 } })).body.error.code, 'GENERATION_INPUT_CONFLICT')
  assert.equal((await call(`${base}/steps/appearance/accept`, 'POST', { operation_id: uuid(), expected_revision: 0, content: { summary: 'x' } })).body.error.code, 'GENERATION_REVISION_CONFLICT')
  const edited = (await call(`${base}/steps/appearance/accept`, 'POST', { operation_id: uuid(), expected_revision: 1, content: { summary: '我自己写的' } })).body.data
  assert.equal(edited.origin, 'user')
})

test('身边的人只接受用户写的；对白字段被拒；活动文案与时段不符 422 带定位', async t => {
  const call = await startFixture(t)
  await create(call)
  for (const name of ['appearance', 'personality', 'history', 'places']) await acceptLatest(call, name)
  const people = stepOf((await call(base)).body.data, 'people')
  // D14：没有用户内容不能润色；有草稿时只整理措辞，名字照抄、不加人
  const empty = await call(`${base}/steps/people/generate`, 'POST', { operation_id: uuid(), depends_on: people.required_depends_on })
  assert.equal(empty.status, 422)
  assert.equal(empty.body.error.code, 'GENERATION_PEOPLE_INPUT_REQUIRED')
  const draftBody = { operation_id: uuid(), depends_on: people.required_depends_on, draft: { people: [{ name: '阿姨', relation: ' 邻居。 ', encounterable: true, traits: ['爱笑！'] }] } }
  assert.equal((await call(`${base}/steps/people/generate`, 'POST', draftBody)).status, 202)
  const polished = (await call(`${base}/steps/people/generate`, 'POST', draftBody)).body.data
  assert.deepEqual(polished.content.people, [{ name: '阿姨', relation: '邻居', encounterable: true, traits: ['爱笑'] }])
  const invented = await call(`${base}/steps/people/generate`, 'POST', { ...draftBody, operation_id: uuid(), instruction: '帮我编造一点' })
  assert.equal(invented.status, 202)
  const rejected = await call(`${base}/steps/people/generate`, 'POST', { ...draftBody, operation_id: invented.body.data.operation_id, instruction: '帮我编造一点' })
  assert.equal(rejected.body.error.code, 'GENERATION_PERSON_INVENTED')
  assert.equal(rejected.body.error.details.issues[0].field, 'people[0].relation')
  const speech = await call(`${base}/steps/people/accept`, 'POST', { operation_id: uuid(), expected_revision: 0, content: { people: [{ name: '阿岚', relation: '邻居', encounterable: true, speech: '你好' }] } })
  assert.equal(speech.body.error.details.issues[0].field, 'people[0].speech')
  const ok = await call(`${base}/steps/people/accept`, 'POST', { operation_id: uuid(), expected_revision: 0, content: { people: [{ name: '阿岚', relation: '隔壁面包店老板', encounterable: true }] } })
  assert.equal(ok.body.data.origin, 'user')

  const rhythm = stepOf(ok.body.data, 'rhythm')
  const sample = await draw(call, 'rhythm', rhythm.required_depends_on)
  const content = structuredClone(sample.content)
  content.activities[0].material = '一整天都在店里'
  const mismatch = await call(`${base}/steps/rhythm/accept`, 'POST', { operation_id: uuid(), expected_revision: 0, candidate_id: sample.candidate_id, content })
  assert.equal(mismatch.status, 422)
  assert.equal(mismatch.body.error.code, 'ACTIVITY_TEXT_SLOT_MISMATCH')
  assert.equal(mismatch.body.error.details.issues[0].field, 'activities[0].material')
})

test('组装与写包：预览 saved:false、列出默认值；写包 202 后完成、重放、不转正；预览过期 409；缺头像定位', async t => {
  const call = await startFixture(t)
  await create(call)
  await acceptLatest(call, 'appearance')
  const preview = (await call(`${base}/assemble`, 'POST', {})).body.data
  assert.equal(preview.saved, false)
  assert.ok(preview.defaults_used.includes('personality'))
  assert.ok(!preview.defaults_used.includes('people'))
  assert.ok(preview.files['persona/prompt.txt'])
  const body = { operation_id: uuid(), preview_revision: preview.preview_revision }
  assert.equal((await call(`${base}/apply`, 'POST', body)).status, 202)
  const done = (await call(`${base}/apply`, 'POST', body)).body.data
  assert.equal(done.status, 'completed')
  assert.equal(done.runtime_applied, false)
  assert.equal((await call(`${base}/apply`, 'POST', body)).body.data.replayed, true)
  assert.equal((await call(`${base}/apply`, 'POST', { operation_id: uuid(), preview_revision: `sha256:${'0'.repeat(64)}` })).body.error.code, 'GENERATION_REVISION_CONFLICT')
  await call('/__fixture__/generation?avatar=missing')
  const missing = await call(`${base}/assemble`, 'POST', {})
  assert.equal(missing.body.error.details.issues[0].code, 'AVATAR_REQUIRED')
})

test('D11（K12）：生成可附带草稿，只用于这一次；宽松校验，未知字段或超长 422 带 draft.* 定位', async t => {
  const call = await startFixture(t)
  await create(call)
  const body = { operation_id: uuid(), depends_on: {}, draft: { hair: '银色短发，发尾有点翘', summary: '' } }
  assert.equal((await call(`${base}/steps/appearance/generate`, 'POST', body)).status, 202)
  const candidate = (await call(`${base}/steps/appearance/generate`, 'POST', body)).body.data
  assert.equal(candidate.content.hair, '银色短发，发尾有点翘', '冲突的字段以草稿为准')
  assert.ok(candidate.content.summary, '草稿里空着的字段由模型补')
  assert.equal(stepOf((await call(base)).body.data, 'appearance').status, 'empty', '草稿不保存')

  const unknown = await call(`${base}/steps/appearance/generate`, 'POST', { operation_id: uuid(), depends_on: {}, draft: { voice: '低' } })
  assert.equal(unknown.status, 422)
  assert.equal(unknown.body.error.code, 'GENERATION_CANDIDATE_INVALID')
  assert.equal(unknown.body.error.details.issues[0].field, 'draft')

  const long = await call(`${base}/steps/appearance/generate`, 'POST', { operation_id: uuid(), depends_on: {}, draft: { hair: '长'.repeat(201) } })
  assert.equal(long.status, 422)
  assert.deepEqual([long.body.error.details.issues[0].step, long.body.error.details.issues[0].field], ['appearance', 'draft.hair'])
  const item = await call(`${base}/steps/appearance/generate`, 'POST', { operation_id: uuid(), depends_on: {}, draft: { features: ['痣'.repeat(101)] } })
  assert.equal(item.body.error.details.issues[0].field, 'draft.features[0]')
})

test('D7（K9）：外貌生成附带一次性图片，候选与采纳后的步骤带 source_image；会话 source 不变；其他步骤与格式受限', async t => {
  const call = await startFixture(t)
  const session = await create(call)
  const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3]).toString('base64')
  const body = { operation_id: uuid(), depends_on: {}, image: { media_type: 'image/png', data: png } }
  assert.equal((await call(`${base}/steps/appearance/generate`, 'POST', body)).status, 202)
  const candidate = (await call(`${base}/steps/appearance/generate`, 'POST', body)).body.data
  assert.match(candidate.source_image, /^sha256:/)
  assert.equal((await call(base)).body.data.source.image, session.source.image, '附带的图片不改会话 source')

  const accepted = (await call(`${base}/steps/appearance/accept`, 'POST', {
    operation_id: uuid(), expected_revision: 0, candidate_id: candidate.candidate_id, content: { ...candidate.content, hair: '改过的头发' }
  })).body.data
  assert.equal(accepted.origin, 'user_edited')
  assert.equal(stepOf(accepted, 'appearance').source_image, candidate.source_image)

  const other = { operation_id: uuid(), depends_on: stepOf(accepted, 'personality').required_depends_on, image: { media_type: 'image/png', data: png } }
  assert.equal((await call(`${base}/steps/personality/generate`, 'POST', other)).body.error.code, 'INVALID_INPUT')
  const gif = { operation_id: uuid(), depends_on: {}, image: { media_type: 'image/gif', data: png } }
  assert.equal((await call(`${base}/steps/appearance/generate`, 'POST', gif)).status, 415)

  await call('/__fixture__/generation?image=unsupported')
  const refused = { operation_id: uuid(), depends_on: {}, image: { media_type: 'image/png', data: png } }
  await call(`${base}/steps/appearance/generate`, 'POST', refused)
  assert.equal((await call(`${base}/steps/appearance/generate`, 'POST', refused)).body.error.code, 'GENERATION_IMAGE_UNSUPPORTED')
})

test('G40：?voice=v2 之后新建的会话是 role-generation-v6，说话方式两步出五档 + 别扭的候选', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/generation?reset=1&voice=v2&seed=mint')
  const session = (await call('/v1/roles/mint/generation')).body.data
  assert.equal(session.prompt_version, 'role-generation-v6')
  const style = session.steps.find(step => step.step === 'speaking_style')
  assert.deepEqual(Object.keys(style.content.limits), ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance'])
  await call('/__fixture__/generation?reset=1')
})
