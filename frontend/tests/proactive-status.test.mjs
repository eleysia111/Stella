/**
 * G21 伴侣主页「主动消息」（D18）的文案：配额、关系来源、没发的原因、下一次时间、渠道没运行。
 * 与 providers-ui.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'
import { PROACTIVE_PRESETS } from './fixtures/schedule-fixture.mjs'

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

const time = await load('utils/time.ts')
const tier = await load('utils/relationshipTier.ts', { '@/api/wechatChannel': { RELATIONSHIP_TIERS: ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance'], DEFAULT_MIN_TIER: 'close' } })
const proactive = await load('utils/proactiveStatus.ts', { './relationshipTier': tier, './time': time })
const now = new Date('2026-11-05T16:00:00+08:00')
const describe = (preset, extra = {}) => proactive.describeProactive(PROACTIVE_PRESETS[preset](), { name: '白羽', channelRunning: true, now, ...extra })

test('在发但刚说过话：配额、关系来自最低关系、原因和下一次时间（今天的只写时刻）', () => {
  const view = describe('silence')
  assert.equal(view.tone, 'waiting')
  assert.equal(view.headline, '今天已发 0 条 / 配额 3 条')
  assert.equal(view.tier, '关系：亲近（你设的最低关系）')
  assert.equal(view.detail, '今天 15:10 没发：你刚说过话，白羽会等一会儿再主动找你')
  assert.equal(view.next, '下一次最早 今天 17:02')
})

test('发了一条：写为什么找你；关系是聊出来的', () => {
  const view = describe('sent')
  assert.equal(view.tone, 'ok')
  assert.equal(view.tier, '关系：亲近（聊出来的）')
  assert.equal(view.detail, '今天 14:20 主动发了一条：想跟你分享一件事')
  assert.equal(view.next, null)
})

test('K31：正文没发出去（action=failed）写「没发出去」，不算今天已发', () => {
  const status = { ...PROACTIVE_PRESETS.sent(), sent_today: 0,
    last_decision: { at: '2026-11-05T09:19:12+08:00', action: 'failed', reason: 'text_send_failed', next_at: null } }
  const view = proactive.describeProactive(status, { name: '白羽', channelRunning: true, now })
  assert.equal(view.tone, 'waiting')
  assert.equal(view.headline, '今天已发 0 条 / 配额 3 条')
  assert.equal(view.detail, '今天 09:19 没发出去：写好了，但正文没能发出去，不算今天已发，下一轮再试')
})

test('配额用完、夜间免打扰（跨天给日期）、陌生档、未登记的原因原样显示', () => {
  assert.match(describe('quota').detail, /没发：今天的配额用完了$/)
  assert.equal(describe('quota').next, '下一次：明天重新计数')
  assert.equal(describe('unknown').next, null)
  const quiet = describe('quiet')
  assert.match(quiet.detail, /没发：现在是夜间免打扰时段$/)
  assert.match(quiet.next, /^下一次最早 11\/6 07:00$/)
  assert.equal(describe('stranger').tier, '关系：陌生（你设的最低关系）')
  assert.match(describe('unknown').detail, /没发：brand_new_reason$/)
})

test('没在发：渠道没运行 / 没打开主动消息 / 没有对象 / 读不出', () => {
  const stopped = describe('off', { channelRunning: false })
  assert.equal(stopped.tone, 'off')
  assert.match(stopped.headline, /只在微信渠道运行时才会发/)
  assert.equal(stopped.fix, true)
  assert.match(describe('off').headline, /没有打开主动消息，白羽不会先找你/)
  assert.match(describe('no_target').headline, /指定「这就是我」/)
  assert.equal(describe('null').tone, 'unknown')
  assert.equal(describe('fresh').detail, '今天还没有做过决定')
})

test('原因码都有中文，且不残留 {name}', () => {
  for (const code of Object.keys(proactive.PROACTIVE_REASON_TEXT)) {
    assert.doesNotMatch(proactive.proactiveReasonText(code, '白羽'), /\{name\}/, code)
  }
})
