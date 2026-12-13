/**
 * 供应商中心（F7）用到的 fixture 端点按返工文档目标契约返回（R2 / R3 / N1）。
 * 锁住形状与每个错误码，避免 fixture 自己漂移；联调时拿这里对照后端。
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
  return async (path, method = 'GET', body) => {
    const response = await fetch(`${base}${path}`, {
      method,
      ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    })
    return { status: response.status, body: await response.json() }
  }
}

const OFFSET = /[+-]\d{2}:\d{2}$/
const providersOf = async call => (await call('/v1/settings')).body.data.providers

/** 统一包络（R13）：success=false、error.code、meta.request_id */
function assertError(response, status, code) {
  assert.equal(response.status, status, `${code}: HTTP ${response.status}`)
  assert.equal(response.body.success, false)
  assert.equal(response.body.error.code, code)
  assert.equal(typeof response.body.error.message, 'string')
  assert.ok(response.body.meta.request_id)
}

test('列表按 N1 / D10：每项带 active / selected_model / last_tests，密钥只给是否已配置', async t => {
  const call = await startFixture(t)
  const providers = await providersOf(call)
  assert.equal(providers.filter(item => item.active === true).length, 1)
  for (const item of providers) {
    assert.equal(item.apiKey, '')
    assert.equal(typeof item.apiKeyConfigured, 'boolean')
    assert.ok(['openai', 'custom'].includes(item.type))
    assert.ok('selected_model' in item)
    assert.ok(item.last_tests && typeof item.last_tests === 'object', `${item.id} 一定有 last_tests`)
    for (const [mode, entry] of Object.entries(item.last_tests)) {
      assert.ok(['models', 'generation'].includes(mode))
      assert.equal(entry.mode, mode, '每一项的 mode 与键一致')
      assert.match(entry.tested_at, OFFSET)
      assert.equal(Number.isInteger(entry.latency_ms), true)
      assert.equal('error_code' in entry, entry.ok === false, '只有失败时才带 error_code')
    }
  }
  const main = providers.find(item => item.id === 'provider-main')
  assert.deepEqual(Object.keys(main.last_tests).sort(), ['generation', 'models'])
  assert.deepEqual(main.last_test, main.last_tests.generation, '旧字段 last_test 取两项中较新的一项')
  assert.equal(providers.find(item => item.active).apiKeyConfigured, true)

  // onboarding：没有使用中的，也没有选模型
  await call('/__fixture__/system?preset=onboarding')
  const fresh = await providersOf(call)
  assert.ok(fresh.every(item => item.active === false && item.selected_model === null))
})

test('增删改：POST 201、PUT 不带 apiKey 不改密钥、响应从不回显密钥原文', async t => {
  const call = await startFixture(t)
  const created = await call('/v1/settings/providers', 'POST', {
    id: 'provider-new', name: '新供应商', type: 'openai', endpoint: 'https://api.example.invalid/v1',
    apiKey: 'sk-secret-should-not-echo', enabled: true, description: ''
  })
  assert.equal(created.status, 201)
  assert.equal(created.body.data.apiKey, '')
  assert.equal(created.body.data.apiKeyConfigured, true)
  assert.equal(created.body.data.active, false)
  assert.equal(created.body.data.applied, true)
  assert.equal(created.body.data.requires_restart, false)
  assert.ok(!JSON.stringify(created.body).includes('sk-secret'))

  assertError(await call('/v1/settings/providers', 'POST', { ...created.body.data, apiKeyConfigured: undefined, applied: undefined }), 422, 'INVALID_INPUT')
  assertError(await call('/v1/settings/providers', 'POST', {
    id: 'provider-new', name: '重复', type: 'openai', endpoint: 'https://a.invalid/v1'
  }), 409, 'CONFLICT')
  assertError(await call('/v1/settings/providers', 'POST', { id: 'x', name: 'x', type: 'grpc', endpoint: 'https://a.invalid/v1' }), 422, 'INVALID_INPUT')
  assertError(await call('/v1/settings/providers', 'POST', { id: 'y', name: 'y', type: 'openai', endpoint: 'https://u:p@a.invalid/v1' }), 422, 'INVALID_INPUT')

  const patched = await call('/v1/settings/providers/provider-new', 'PUT', { name: '改名了', selected_model: 'fixture-chat-large' })
  assert.equal(patched.status, 200)
  assert.equal(patched.body.data.name, '改名了')
  assert.equal(patched.body.data.apiKeyConfigured, true, '不带 apiKey 时保留原密钥')

  const one = await call('/v1/settings/providers/provider-new')
  assert.equal(one.body.data.selected_model, 'fixture-chat-large')
  assert.equal(one.body.data.apiKey, '')

  const deleted = await call('/v1/settings/providers/provider-new', 'DELETE')
  assert.equal(deleted.body.data.deleted, true)
  assert.ok(!(await providersOf(call)).some(item => item.id === 'provider-new'))
})

test('N1：设为使用中返回 {provider_id, model, applied, requires_restart}，并登记待重启', async t => {
  const call = await startFixture(t)
  // console preset 自带一条角色人设待重启（带 role_id，重启不会清掉，N2 契约 §3）；这里只看供应商条目
  assert.equal((await call('/v1/system/state')).body.data.pending_restart.some(item => item.kind === 'provider'), false)

  const switched = await call('/v1/settings/active-provider', 'PUT', { provider_id: 'provider-local' })
  assert.equal(switched.status, 200)
  assert.deepEqual(Object.keys(switched.body.data).sort(), ['applied', 'model', 'provider_id', 'requires_restart'])
  assert.equal(switched.body.data.provider_id, 'provider-local')
  assert.equal(switched.body.data.model, 'fixture-chat-small')
  assert.equal(switched.body.data.requires_restart, true)
  const providers = await providersOf(call)
  assert.deepEqual(providers.filter(item => item.active).map(item => item.id), ['provider-local'])
  const pending = (await call('/v1/system/state')).body.data.pending_restart
  assert.ok(pending.some(item => item.kind === 'provider' && OFFSET.test(item.since)))

  // apply=live：可以热切换时 applied=true，不登记待重启
  await call('/__fixture__/providers?apply=live')
  const live = await call('/v1/settings/active-provider', 'PUT', { provider_id: 'provider-main' })
  assert.equal(live.body.data.applied, true)
  assert.equal(live.body.data.requires_restart, false)
})

test('N1：使用中的不能删（409 PROVIDER_IN_USE），没选模型不能设为使用中（422 MODEL_NOT_SELECTED）', async t => {
  const call = await startFixture(t)
  assertError(await call('/v1/settings/providers/provider-main', 'DELETE'), 409, 'PROVIDER_IN_USE')

  await call('/v1/settings/providers', 'POST', { id: 'provider-bare', name: '没模型', type: 'custom', endpoint: 'http://127.0.0.1:9/v1' })
  assertError(await call('/v1/settings/active-provider', 'PUT', { provider_id: 'provider-bare' }), 422, 'MODEL_NOT_SELECTED')
  assertError(await call('/v1/settings/providers/provider-bare/test', 'POST', { mode: 'generation' }), 422, 'MODEL_NOT_SELECTED')
  // 使用中的供应商不能把模型清空
  assertError(await call('/v1/settings/providers/provider-main', 'PUT', { selected_model: null }), 422, 'MODEL_NOT_SELECTED')
})

test('R2：不存在的 id 一律 404 PROVIDER_NOT_FOUND', async t => {
  const call = await startFixture(t)
  assertError(await call('/v1/settings/providers/nope'), 404, 'PROVIDER_NOT_FOUND')
  assertError(await call('/v1/settings/providers/nope', 'PUT', { name: 'x' }), 404, 'PROVIDER_NOT_FOUND')
  assertError(await call('/v1/settings/providers/nope', 'DELETE'), 404, 'PROVIDER_NOT_FOUND')
  assertError(await call('/v1/settings/providers/nope/models'), 404, 'PROVIDER_NOT_FOUND')
  assertError(await call('/v1/settings/providers/nope/test', 'POST', {}), 404, 'PROVIDER_NOT_FOUND')
  assertError(await call('/v1/settings/active-provider', 'PUT', { provider_id: 'nope' }), 404, 'PROVIDER_NOT_FOUND')
})

test('R3：/test 默认 models，generation 返回 {reachable, latency_ms, model, generation_ok}；成功写进 last_tests 对应项', async t => {
  const call = await startFixture(t)
  const models = await call('/v1/settings/providers/provider-main/test', 'POST', {})
  assert.equal(models.body.data.tested, 'models')
  assert.equal(models.body.data.reachable, true)
  assert.equal(typeof models.body.data.latency_ms, 'number')
  assert.equal(models.body.data.modelCount, 37)

  const generation = await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'generation' })
  assert.deepEqual(Object.keys(generation.body.data).sort(), ['generation_ok', 'latency_ms', 'model', 'reachable'])
  assert.equal(generation.body.data.generation_ok, true)
  assert.equal(generation.body.data.model, 'fixture-chat-large')
  const last = (await providersOf(call)).find(item => item.id === 'provider-main').last_tests.generation
  assert.equal(last.mode, 'generation')
  assert.equal(last.ok, true)
  assert.match(last.tested_at, OFFSET)

  assertError(await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'chat' }), 422, 'INVALID_INPUT')

  const list = await call('/v1/settings/providers/provider-main/models')
  assert.equal(list.body.data.provider_id, 'provider-main')
  assert.equal(list.body.data.models.length, 37)
  assert.deepEqual(Object.keys(list.body.data.models[0]).sort(), ['id', 'name'])
})

const UPSTREAM = [
  ['UPSTREAM_UNAUTHORIZED', 502, 401],
  ['UPSTREAM_NOT_FOUND', 502, 404],
  ['UPSTREAM_RATE_LIMITED', 502, 429],
  ['UPSTREAM_SERVER_ERROR', 502, 503],
  ['UPSTREAM_INVALID_RESPONSE', 502, 200],
  ['UPSTREAM_TIMEOUT', 504, undefined],
  ['UPSTREAM_UNREACHABLE', 502, undefined]
]

test('R2：每个 UPSTREAM_* 都能注入，details 带 reachable / latency_ms / upstream_status，失败写进 last_tests 对应项', async t => {
  const call = await startFixture(t)
  for (const [code, status, upstream] of UPSTREAM) {
    await call('/__fixture__/providers?fault=reset')
    assert.equal((await call(`/__fixture__/providers?fault=${code}&on=models&provider=provider-local`)).status, 200)
    const failed = await call('/v1/settings/providers/provider-local/test', 'POST', { mode: 'models' })
    assertError(failed, status, code)
    const details = failed.body.error.details
    assert.equal(details.reachable, false)
    assert.ok('latency_ms' in details)
    assert.equal(details.upstream_status, upstream, `${code} upstream_status`)
    assert.ok(!JSON.stringify(failed.body).includes('sk-'), '不回显密钥')

    // 同一注入也作用于「获取模型」
    assertError(await call('/v1/settings/providers/provider-local/models'), status, code)
    // on=models 不影响生成测试
    assert.equal((await call('/v1/settings/providers/provider-local/test', 'POST', { mode: 'generation' })).status, 200)

    // D10：生成测试通过，不会把刚才失败的连接测试盖掉
    const tests = (await providersOf(call)).find(item => item.id === 'provider-local').last_tests
    assert.deepEqual([tests.models.ok, tests.models.error_code], [false, code])
    assert.equal(tests.generation.ok, true)
  }

  await call('/__fixture__/providers?fault=reset')
  await call('/__fixture__/providers?fault=UPSTREAM_RATE_LIMITED&on=generation')
  assertError(await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'generation' }), 502, 'UPSTREAM_RATE_LIMITED')
  const last = (await providersOf(call)).find(item => item.id === 'provider-main').last_tests.generation
  assert.deepEqual([last.mode, last.ok, last.error_code], ['generation', false, 'UPSTREAM_RATE_LIMITED'])
})

test('D10：两种测试分开存，测一种不改写另一种；配置指纹变了两项一起清空', async t => {
  const call = await startFixture(t)
  const mainOf = async () => (await providersOf(call)).find(item => item.id === 'provider-main')
  const before = await mainOf()

  assert.equal((await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'models' })).status, 200)
  const afterModels = await mainOf()
  assert.deepEqual(afterModels.last_tests.generation, before.last_tests.generation, '测连接不改写生成那一项')
  assert.deepEqual(afterModels.last_test, afterModels.last_tests.models, '旧字段取较新的一项')

  await call('/__fixture__/providers?fault=UPSTREAM_TIMEOUT&on=generation&provider=provider-main')
  assertError(await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'generation' }), 504, 'UPSTREAM_TIMEOUT')
  const afterFail = await mainOf()
  assert.deepEqual(afterFail.last_tests.models, afterModels.last_tests.models, '测生成不改写连接那一项')
  assert.equal(Number.isInteger(afterFail.last_tests.generation.latency_ms), true, '超时也记整数耗时')
  await call('/__fixture__/providers?fault=reset')

  // 只改名称：指纹不变，记录保留
  assert.equal((await call('/v1/settings/providers/provider-main', 'PUT', { name: '主力（改名）' })).status, 200)
  assert.deepEqual(Object.keys((await mainOf()).last_tests).sort(), ['generation', 'models'])

  // 改地址：两项一起失效
  const changed = await call('/v1/settings/providers/provider-main', 'PUT', { endpoint: 'https://api2.example.invalid/v1' })
  assert.deepEqual(changed.body.data.last_tests, {})
  assert.equal(changed.body.data.last_test, null)
  assert.deepEqual((await mainOf()).last_tests, {})
})

test('注入控制：非 UPSTREAM 码也能强制；列表读取可注入失败；非法参数 422', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/providers?fault=PROVIDER_NOT_FOUND&provider=provider-main')
  assertError(await call('/v1/settings/providers/provider-main/test', 'POST', {}), 404, 'PROVIDER_NOT_FOUND')
  await call('/__fixture__/providers?fault=reset')

  await call('/__fixture__/providers?list=503')
  assert.equal((await call('/v1/settings')).status, 503)
  await call('/__fixture__/providers?list=reset')
  assert.equal((await call('/v1/settings')).status, 200)

  assert.equal((await call('/__fixture__/providers?fault=NOPE')).status, 422)
  assert.equal((await call('/__fixture__/providers?on=sometimes')).status, 422)
  const state = (await call('/__fixture__/providers')).body.data
  assert.ok(state.codes.includes('UPSTREAM_TIMEOUT'))
})

test('degraded：主力供应商密钥失效是持续状态，再测仍是 UPSTREAM_UNAUTHORIZED', async t => {
  const call = await startFixture(t, { FIXTURE_SYSTEM: 'degraded' })
  const main = (await providersOf(call)).find(item => item.id === 'provider-main')
  assert.equal(main.last_tests.generation.error_code, 'UPSTREAM_UNAUTHORIZED')
  assertError(await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'generation' }), 502, 'UPSTREAM_UNAUTHORIZED')
  await call('/__fixture__/system?preset=console')
  assert.equal((await call('/v1/settings/providers/provider-main/test', 'POST', {})).status, 200)
})

test('V1-B2：未保存的配置可以直接测试，models 返回模型列表；不落库、不写 last_test、不回显 key', async t => {
  const call = await startFixture(t)
  const before = await providersOf(call)
  const draft = { mode: 'models', type: 'openai', endpoint: 'https://draft.example.invalid/v1', apiKey: 'sk-draft-secret', selected_model: null, provider_id: null }
  const models = await call('/v1/settings/providers/test', 'POST', draft)
  assert.equal(models.status, 200)
  assert.deepEqual(Object.keys(models.body.data).sort(), ['latency_ms', 'modelCount', 'models', 'reachable', 'tested'])
  assert.equal(models.body.data.tested, 'models')
  assert.equal(models.body.data.models.length, models.body.data.modelCount)
  assert.deepEqual(Object.keys(models.body.data.models[0]).sort(), ['id', 'name'])
  assert.ok(!JSON.stringify(models.body).includes('sk-draft-secret'))

  const generation = await call('/v1/settings/providers/test', 'POST', { ...draft, mode: 'generation', selected_model: 'fixture-chat-large' })
  assert.deepEqual(generation.body.data, { reachable: true, latency_ms: generation.body.data.latency_ms, model: 'fixture-chat-large', generation_ok: true })

  const missingModel = await call('/v1/settings/providers/test', 'POST', { ...draft, mode: 'generation' })
  assert.equal(missingModel.status, 422)
  assert.equal(missingModel.body.error.code, 'MODEL_NOT_SELECTED')

  assert.deepEqual(await providersOf(call), before, '草稿测试不落库、不写 last_test')
  const pending = (await call('/v1/system/state')).body.data.pending_restart
  assert.deepEqual(pending.filter(item => item.kind === 'provider'), [])
})

test('V1-B2：省略 apiKey 只能在地址没改时沿用已保存的 key，否则 422 API_KEY_REQUIRED', async t => {
  const call = await startFixture(t)
  const [saved] = await providersOf(call)
  const reuse = { mode: 'models', type: saved.type, endpoint: saved.endpoint, provider_id: saved.id }
  assert.equal((await call('/v1/settings/providers/test', 'POST', reuse)).status, 200)

  const moved = await call('/v1/settings/providers/test', 'POST', { ...reuse, endpoint: 'https://elsewhere.example.invalid/v1' })
  assert.equal(moved.status, 422)
  assert.equal(moved.body.error.code, 'API_KEY_REQUIRED')

  const noId = await call('/v1/settings/providers/test', 'POST', { mode: 'models', type: 'openai', endpoint: saved.endpoint })
  assert.equal(noId.body.error.code, 'API_KEY_REQUIRED')

  const unknown = await call('/v1/settings/providers/test', 'POST', { ...reuse, provider_id: 'no-such-provider' })
  assert.equal(unknown.status, 404)
  assert.equal(unknown.body.error.code, 'PROVIDER_NOT_FOUND')

  const badEndpoint = await call('/v1/settings/providers/test', 'POST', { ...reuse, endpoint: 'ftp://x', apiKey: 'k' })
  assert.equal(badEndpoint.status, 422)
  assert.equal(badEndpoint.body.error.code, 'INVALID_INPUT')
})

test('V1-B2：UPSTREAM_* 沿用已有错误码与状态，details 不带 key', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/providers?fault=UPSTREAM_UNAUTHORIZED&provider=draft&on=models')
  const failed = await call('/v1/settings/providers/test', 'POST', {
    mode: 'models', type: 'openai', endpoint: 'https://draft.example.invalid/v1', apiKey: 'sk-leak-check', provider_id: null
  })
  assert.equal(failed.status, 502)
  assert.equal(failed.body.error.code, 'UPSTREAM_UNAUTHORIZED')
  assert.equal(failed.body.error.details.upstream_status, 401)
  assert.ok(!JSON.stringify(failed.body).includes('sk-leak-check'))
})

test('N12 §2：生图供应商——kind 创建后不能改、测试三项写进 last_tests.image、对话和生图各有一个使用中', async t => {
  const call = await startFixture(t)
  // 旧数据没有 kind 的一律按对话处理；fixture 给的是 chat
  assert.ok((await providersOf(call)).every(item => item.kind === 'chat'))

  const created = await call('/v1/settings/providers', 'POST', {
    id: 'provider-img', kind: 'image', name: '我的生图', type: 'openai', endpoint: 'https://img.example.invalid/v1', apiKey: 'sk-img', selected_model: 'gpt-image-1'
  })
  assert.equal(created.status, 201)
  assert.equal(created.body.data.kind, 'image')
  assertError(await call('/v1/settings/providers', 'POST', { id: 'x', kind: 'video', name: 'x', type: 'openai', endpoint: 'https://x.invalid/v1' }), 422, 'INVALID_INPUT')
  assertError(await call('/v1/settings/providers/provider-img', 'PUT', { kind: 'chat' }), 422, 'INVALID_INPUT')
  // 对话的使用中接口不收生图供应商；生图的接口没测过返回 409 CONFLICT reason=image_test_required（K19a）
  assertError(await call('/v1/settings/active-provider', 'PUT', { provider_id: 'provider-img' }), 422, 'INVALID_INPUT')
  const untested = await call('/v1/settings/active-image-provider', 'PUT', { provider_id: 'provider-img' })
  assertError(untested, 409, 'CONFLICT')
  assert.equal(untested.body.error.details.reason, 'image_test_required')
  assertError(await call('/v1/settings/active-image-provider', 'PUT', { provider_id: 'provider-main' }), 422, 'INVALID_INPUT')
  // image 测试只对生图供应商，生图供应商没有对话的「测试生成」
  assertError(await call('/v1/settings/providers/provider-main/test', 'POST', { mode: 'image' }), 422, 'INVALID_INPUT')
  assertError(await call('/v1/settings/providers/provider-img/test', 'POST', { mode: 'generation' }), 422, 'INVALID_INPUT')

  await call('/__fixture__/providers?image_test=edits_unsupported')
  const tested = await call('/v1/settings/providers/provider-img/test', 'POST', { mode: 'image' })
  assert.equal(tested.status, 200)
  assert.deepEqual(Object.keys(tested.body.data).sort(), ['edits_ok', 'error_code', 'generations_ok', 'latency_ms', 'mode', 'ok', 'tested_at', 'transparent'])
  assert.equal(tested.body.data.edits_ok, false)
  assert.equal(tested.body.data.ok, false, 'K19a：ok 要三项都通过')
  const saved = (await providersOf(call)).find(item => item.id === 'provider-img')
  assert.deepEqual(saved.last_tests.image, tested.body.data)
  assert.equal(saved.apiKey, '')

  // edits 不通过也能设为使用中（§2.2 第 8 条）；只换生图的使用中，对话的不动
  const activated = await call('/v1/settings/active-image-provider', 'PUT', { provider_id: 'provider-img' })
  assert.equal(activated.status, 200)
  assert.equal(activated.body.data.edits_ok, false)
  const after = await providersOf(call)
  assert.deepEqual(after.filter(item => item.active).map(item => item.id).sort(), ['provider-img', 'provider-main'])
  assertError(await call('/v1/settings/providers/provider-img', 'DELETE'), 409, 'PROVIDER_IN_USE')

  // 上游审核拒绝映射为 IMAGE_GENERATION_REJECTED，同样记一条失败
  await call('/__fixture__/providers?fault=IMAGE_GENERATION_REJECTED&on=generation&provider=provider-img')
  assertError(await call('/v1/settings/providers/provider-img/test', 'POST', { mode: 'image' }), 502, 'IMAGE_GENERATION_REJECTED')
  const failed = (await providersOf(call)).find(item => item.id === 'provider-img').last_tests.image
  assert.equal(failed.ok, false)
  assert.equal(failed.error_code, 'IMAGE_GENERATION_REJECTED')

  // 取消生图使用中，对话的不受影响
  assert.equal((await call('/v1/settings/active-image-provider', 'DELETE')).status, 200)
  assert.deepEqual((await providersOf(call)).filter(item => item.active).map(item => item.id), ['provider-main'])
})
