/**
 * 供应商中心（F7）的纯函数：测试结果文案、状态灯、上游状态码说明、旧 localStorage 迁移。
 * 与 infra.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const srcRoot = new URL('../src/', import.meta.url)

async function load(path, deps = {}) {
  const source = await readFile(new URL(path, srcRoot), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }
  })
  const module = { exports: {} }
  vm.runInNewContext(outputText, {
    module,
    exports: module.exports,
    require: specifier => {
      if (deps[specifier]) return deps[specifier]
      throw new Error(`unexpected require ${specifier}`)
    },
    Object, Array, String, Number, Boolean, JSON, Math, Date, Map, Set, RegExp, Intl, Error
  }, { filename: path })
  return module.exports
}

const errors = await load('api/errors.ts')
const time = await load('utils/time.ts')
const providers = await load('utils/providers.ts', { '@/api/errors': errors, './time': time })
/** vm 里造的对象原型来自另一个 realm，deepEqual 前先转成普通值 */
const plain = value => JSON.parse(JSON.stringify(value))

test('预设：地址都是 http(s)，只有「自定义」留空；本地服务指向回环地址', () => {
  for (const preset of providers.PROVIDER_PRESETS) {
    if (preset.key === 'custom') {
      assert.equal(preset.endpoint, '')
      continue
    }
    assert.match(preset.endpoint, /^https?:\/\/[^/]+/)
    assert.ok(!preset.endpoint.endsWith('/'), `${preset.key} 不带结尾斜杠`)
  }
  const local = providers.PROVIDER_PRESETS.filter(preset => preset.key === 'ollama' || preset.key === 'lmstudio')
  assert.ok(local.every(preset => preset.endpoint.startsWith('http://127.0.0.1:')))
})

test('测试结果文案：models「可连接 · 延迟 · N 个模型」，generation「生成正常 · 延迟 · 模型」', () => {
  assert.equal(providers.testResultText({ id: 'p', tested: 'models', reachable: true, latency_ms: 142, modelCount: 37 }, 'models'), '可连接 · 142 ms · 37 个模型')
  assert.equal(
    // 与 R3 一致：生成模式的响应里没有 tested
    providers.testResultText({ reachable: true, latency_ms: 1820, model: 'm', generation_ok: true }, 'generation'),
    '生成正常 · 1.8 s · m'
  )
  assert.equal(providers.formatLatency(null), '')
})

test('最近一次测试：没有记录是 unknown；失败按 error_code 选文案，未登记的原样显示；时间按 Asia/Shanghai', () => {
  assert.equal(providers.lastTestSummary(null).status, 'unknown')
  const failed = providers.lastTestSummary({ mode: 'generation', ok: false, latency_ms: 412, tested_at: '2026-11-08T09:58:12+08:00', error_code: 'UPSTREAM_UNAUTHORIZED' })
  assert.equal(failed.status, 'error')
  assert.equal(failed.label, '生成测试失败')
  assert.match(failed.detail, /密钥/)
  assert.match(failed.detail, /09:58/)
  const unknown = providers.lastTestSummary({ mode: 'models', ok: false, latency_ms: null, tested_at: '2026-11-08T01:58:12Z', error_code: 'SOMETHING_NEW' })
  assert.match(unknown.detail, /SOMETHING_NEW/)
  assert.match(unknown.detail, /09:58/, 'UTC 01:58 显示为上海 09:58，与本机时区无关')
  const ok = providers.lastTestSummary({ mode: 'models', ok: true, latency_ms: 142, tested_at: 'bad', error_code: null })
  assert.deepEqual(plain([ok.status, ok.label, ok.detail]), ['ok', '连接正常 · 142 ms', ''])
})

test('上游状态码只对 UPSTREAM_* 且有 upstream_status 时显示', () => {
  assert.equal(providers.upstreamNote({ status: 502, code: 'UPSTREAM_SERVER_ERROR', message: '', details: { upstream_status: 503 } }), '厂商返回 HTTP 503')
  assert.equal(providers.upstreamNote({ status: 504, code: 'UPSTREAM_TIMEOUT', message: '', details: { latency_ms: null } }), '')
  assert.equal(providers.upstreamNote({ status: 409, code: 'PROVIDER_IN_USE', message: '', details: { upstream_status: 409 } }), '')
})

test('新 id 是单段路径：不含空白和斜杠，中文名退回 custom', () => {
  assert.match(providers.newProviderId('My Provider / v2', 1), /^provider-my-provider-v2-1$/)
  assert.match(providers.newProviderId('主力供应商', 35), /^provider-custom-z$/)
})

test('旧 localStorage 迁移：不提交密钥；跳过已存在和格式不对的；坏 JSON 不抛', () => {
  assert.equal(providers.planLegacyMigration(null, []), null)
  assert.deepEqual(plain(providers.planLegacyMigration('{oops', [])), { candidates: [], skipped: 1, duplicates: 0 })
  assert.deepEqual(plain(providers.planLegacyMigration('{"a":1}', [])), { candidates: [], skipped: 1, duplicates: 0 })

  const legacy = JSON.stringify([
    { id: 'provider_1', name: '旧供应商', type: 'openai', endpoint: 'https://old.invalid/v1', apiKey: 'sk-legacy', enabled: true, description: 'x' },
    { id: 'provider-main', name: '主力供应商', type: 'openai', endpoint: 'https://api.example.invalid/v1', apiKey: '' },
    { id: 'bad/id', name: '同名同址', type: 'custom', endpoint: 'https://same.invalid/v1' },
    { name: '没有地址' },
    null
  ])
  const existing = [
    { id: 'provider-main', name: '主力供应商', type: 'openai', endpoint: 'https://api.example.invalid/v1', apiKey: '', enabled: true },
    { id: 'other', name: '同名同址', type: 'custom', endpoint: 'https://same.invalid/v1', apiKey: '', enabled: true }
  ]
  const plan = providers.planLegacyMigration(legacy, existing)
  assert.equal(plan.candidates.length, 1)
  assert.equal(plan.duplicates, 2)
  assert.equal(plan.skipped, 2)
  const [candidate] = plan.candidates
  assert.equal(candidate.id, 'provider_1')
  assert.equal('apiKey' in candidate, false, '明文密钥不随迁移提交')
  assert.equal(candidate.selected_model, null)
  assert.equal(candidate.description, 'x')
})

test('G7：AI 按钮只看使用中的供应商存在、已启用、选了模型；没测过生成只弱提示', () => {
  const base = { id: 'p', name: '主力', type: 'openai', endpoint: 'https://x/v1', apiKey: '', enabled: true, selected_model: 'm', active: true }
  const generationOk = { mode: 'generation', ok: true, latency_ms: 1, tested_at: '2026-11-23T10:00:00+08:00' }
  const connectOnly = { mode: 'models', ok: true, latency_ms: 1, tested_at: '2026-11-23T10:00:00+08:00' }

  // 不知道（读取失败、旧后端）：不拦，也不提示
  assert.deepEqual(plain(providers.aiProviderGate(undefined)), { blocked: null, hint: null, linkToProviders: false })

  const none = providers.aiProviderGate(null)
  assert.match(none.blocked, /还没有使用中的模型供应商/)
  assert.equal(none.linkToProviders, true)

  assert.match(providers.aiProviderGate({ ...base, enabled: false }).blocked, /「主力」已停用/)
  assert.match(providers.aiProviderGate({ ...base, selected_model: null }).blocked, /还没选模型/)
  assert.match(providers.aiProviderGate({ ...base, selected_model: '  ' }).blocked, /还没选模型/)

  // QuickRouter 的情况：只测过连接，按钮照常可点
  const untested = providers.aiProviderGate({ ...base, last_tests: { models: connectOnly } })
  assert.equal(untested.blocked, null)
  assert.equal(untested.hint, providers.AI_PROVIDER_UNTESTED_HINT)
  assert.equal(providers.aiProviderGate({ ...base, last_tests: {} }).hint, providers.AI_PROVIDER_UNTESTED_HINT)
  assert.equal(providers.aiProviderGate({ ...base, last_tests: { generation: { ...generationOk, ok: false } } }).blocked, null)

  assert.deepEqual(plain(providers.aiProviderGate({ ...base, last_tests: { generation: generationOk } })), { blocked: null, hint: null, linkToProviders: false })
  // D10：生成测过之后又测了连接，较新的是连接，弱提示仍然不出现（G11 改读 last_tests.generation）
  const laterConnect = { ...connectOnly, tested_at: '2026-11-23T11:00:00+08:00' }
  assert.equal(providers.aiProviderGate({ ...base, last_tests: { generation: generationOk, models: laterConnect }, last_test: laterConnect }).hint, null)
  // 旧字段不再读
  assert.equal(providers.aiProviderGate({ ...base, last_test: generationOk }).hint, providers.AI_PROVIDER_UNTESTED_HINT)
})

test('G11：状态灯优先显示生成测试，没有时显示连接测试', () => {
  const generation = { mode: 'generation', ok: false, latency_ms: 412, tested_at: '2026-11-23T10:00:00+08:00', error_code: 'UPSTREAM_UNAUTHORIZED' }
  const models = { mode: 'models', ok: true, latency_ms: 140, tested_at: '2026-11-23T11:00:00+08:00' }
  assert.equal(providers.providerStatusTest({ last_tests: { generation, models } }), generation, '较新的连接测试也不盖住生成测试')
  assert.equal(providers.providerStatusTest({ last_tests: { models } }), models)
  assert.equal(providers.providerStatusTest({ last_tests: {} }), null)
  assert.equal(providers.providerStatusTest({ last_tests: null }), null)
  assert.equal(providers.providerStatusTest(null), null)
  assert.equal(providers.lastTestSummary(providers.providerStatusTest({ last_tests: { generation, models } })).label, '生成测试失败')
})

test('G7：失败说明带出后端的具体原因，未登记的原样显示', () => {
  const failure = (code, details) => ({ status: 502, code, message: '', ...(details ? { details } : {}) })
  assert.match(providers.failureReasonText(failure('UPSTREAM_INVALID_RESPONSE', { reason: 'empty_content' })), /只给了思考过程/)
  assert.match(providers.failureReasonText(failure('AI_OUTPUT_INVALID', { reason: 'json_parse' })), /不是合法的 JSON/)
  assert.equal(providers.failureReasonText(failure('UPSTREAM_INVALID_RESPONSE', { reason: 'weird_shape' })), '原因：weird_shape')
  assert.equal(
    providers.failureReasonText(failure('UPSTREAM_OUTPUT_TRUNCATED', { finish_reason: 'length', upstream_status: 200 })),
    '结束原因 length；厂商返回 HTTP 200'
  )
  assert.equal(providers.failureReasonText(failure('NO_ACTIVE_PROVIDER')), '')

  // 契约 docs/API-ERROR-CONTRACT.md「K6 上游兼容层」列出的 reason 都有中文，不落到「原因：xxx」
  const contract = ['empty_content', 'stream_interrupted', 'content_filter', 'finish_reason', 'content_type', 'no_choices',
    'no_message', 'malformed_frame', 'not_json', 'upstream_error', 'http_status', 'too_large', 'encoding', 'protocol',
    'credential_echo', 'model_list', 'json_parse']
  for (const reason of contract) {
    assert.doesNotMatch(providers.failureReasonText(failure('UPSTREAM_INVALID_RESPONSE', { reason })), /^原因：/, reason)
  }
})

test('N12 §2：生图测试三项、设为使用中的条件、不能带参考图时状态灯标红并写明原因', () => {
  const plainJson = value => JSON.parse(JSON.stringify(value))
  const at = '2026-11-27T10:05:00+08:00'
  assert.deepEqual(plainJson(providers.imageTestRows(null).map(row => row.text)), ['还没有测试', '还没有测试', '还没有测试'])
  const full = { mode: 'image', ok: true, latency_ms: 15100, tested_at: at, generations_ok: true, edits_ok: true, transparent: true }
  assert.deepEqual(plainJson(providers.imageTestRows(full).map(row => [row.status, row.text])), [['ok', '通过'], ['ok', '通过'], ['ok', '支持']])
  const noEdits = { ...full, ok: false, edits_ok: false, transparent: false, error_code: 'UPSTREAM_NOT_FOUND' }
  assert.deepEqual(plainJson(providers.imageTestRows(noEdits).map(row => [row.status, row.text])), [['ok', '通过'], ['error', '未通过'], ['unknown', '不支持，会去掉白底']])

  assert.match(providers.imageActivateBlocker(null), /测试生成一张/)
  assert.equal(providers.imageActivateBlocker({ ...full, ok: false, generations_ok: false }), 'images/generations 没有通过测试，不能设为使用中')
  assert.equal(providers.imageActivateBlocker(noEdits), '', '只有 edits 不通过仍可设为使用中（§2.2 第 8 条）')

  assert.equal(providers.lastTestSummary(noEdits).status, 'error')
  assert.equal(providers.lastTestSummary(noEdits).label, '能生图，但不能带参考图')
  assert.match(providers.lastTestSummary(full).label, /^生图正常/)
  // K19a：ok 要三项都过；只差透明底时仍算正常，写明会去掉白底
  const opaque = { ...full, ok: false, transparent: false }
  assert.equal(providers.lastTestSummary(opaque).status, 'ok')
  assert.match(providers.lastTestSummary(opaque).label, /会去掉白底/)
  assert.equal(providers.lastTestSummary({ ...full, ok: false, generations_ok: false, edits_ok: false, transparent: false, error_code: 'UPSTREAM_UNAUTHORIZED' }).status, 'error')
  // 状态灯优先读生图测试
  assert.equal(providers.providerStatusTest({ last_tests: { image: full, models: { mode: 'models', ok: true, latency_ms: 1, tested_at: at } } }), full)
})
