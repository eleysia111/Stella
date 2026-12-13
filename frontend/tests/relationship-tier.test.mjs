/**
 * G20「这就是我」最低关系（D16）的纯函数：档位顺序、缺省值、效果说明。
 * 与 providers-ui.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑。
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

// wechatChannel.ts 依赖 HTTP 客户端，这里只取它导出的两个常量（与源码一致由下一条用例检查）
const channelSource = await readFile(new URL('api/wechatChannel.ts', srcRoot), 'utf8')
const tiers = JSON.parse(channelSource.match(/RELATIONSHIP_TIERS = (\[[^\]]+\])/)[1].replace(/'/g, '"'))
const defaultTier = channelSource.match(/DEFAULT_MIN_TIER: RelationshipTier = '(\w+)'/)[1]
const tier = await load('utils/relationshipTier.ts', { '@/api/wechatChannel': { RELATIONSHIP_TIERS: tiers, DEFAULT_MIN_TIER: defaultTier } })

test('五档与 Core RelationshipTier 同序，缺省「亲近」，每档都有中文', () => {
  assert.deepEqual(tiers, ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance'])
  assert.equal(defaultTier, 'close')
  assert.deepEqual(tiers.map(item => tier.TIER_LABELS[item]), ['陌生', '熟人', '亲近', '心动', '恋人'])
})

test('滑块下标：不认识或缺省的值落到「亲近」，越界取端点', () => {
  assert.equal(tier.tierIndex(undefined), 2)
  assert.equal(tier.tierIndex('best_friend'), 2)
  assert.equal(tier.tierIndex('stranger'), 0)
  assert.equal(tier.tierAt(-1), 'stranger')
  assert.equal(tier.tierAt(9), 'confirmed_romance')
  assert.equal(tier.tierLabel('unknown_tier'), 'unknown_tier', '未登记的原样显示')
})

test('效果说明用后端给的数值；没给时只显示档位名', () => {
  assert.equal(tier.describeTier('close', { nominal_quota: 3, hard_cap: 5, min_silence_seconds: 7200 }), '亲近：伴侣每天最多主动找你 3 次，你不说话 2 小时后才会找你')
  assert.equal(tier.describeTier('close', undefined), '亲近')
  assert.match(tier.describeTier('stranger', { nominal_quota: 0, hard_cap: 1, min_silence_seconds: 86400 }), /^陌生：伴侣一般不主动找你.*（每天最多 1 次）.*1 天后/)
  assert.match(tier.describeTier('confirmed_romance', { nominal_quota: 4, hard_cap: 6, min_silence_seconds: 1800 }), /4 次.*30 分钟后/)
  assert.equal(tier.compactDuration(5400), '1 小时 30 分钟')
})
