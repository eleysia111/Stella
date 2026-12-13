/**
 * 角色工坊统一编辑区（v1.1.1 G8）的纯函数：字段模板、草稿往返、空白与改动判断。
 * 与 providers-ui.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/utils/generationDraft.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
const module = { exports: {} }
vm.runInNewContext(outputText, { module, exports: module.exports, require: () => ({}), Object, Array, String, JSON, Set }, { filename: 'generationDraft.ts' })
const draft = module.exports
const plain = value => JSON.parse(JSON.stringify(value))

test('G13：AI 生成的草稿只带写了内容的字段；编辑区为空不发送；JSON 写坏时报错不猜', () => {
  const fields = draft.draftFields('appearance', [null])
  const empty = draft.draftsFrom('appearance', fields, null)
  assert.deepEqual(plain(draft.draftForGeneration('appearance', fields, empty)), { draft: null, errors: {} })

  const written = { ...empty, hair: '  银色短发  ', features: '左耳有颗痣\n\n' }
  assert.deepEqual(plain(draft.draftForGeneration('appearance', fields, written)), { draft: { hair: '银色短发', features: ['左耳有颗痣'] }, errors: {} })

  // 只有默认上限：仍算空，不发送
  const speaking = draft.draftFields('speaking_style', [null])
  const defaults = draft.draftsFrom('speaking_style', speaking, null)
  assert.equal(draft.draftForGeneration('speaking_style', speaking, defaults).draft, null)
  // 写了语气，默认上限不跟着发
  assert.deepEqual(plain(draft.draftForGeneration('speaking_style', speaking, { ...defaults, tone: '淡淡的' }).draft), { tone: '淡淡的' })
  // 改过上限就发
  const limits = '{ "stranger": [10, 2], "acquaintance": [30, 3], "close": [45, 4] }'
  assert.deepEqual(plain(draft.draftForGeneration('speaking_style', speaking, { ...defaults, limits }).draft).limits.stranger, [10, 2])

  const broken = draft.draftForGeneration('speaking_style', speaking, { ...defaults, tone: '淡淡的', limits: '{ "stranger": [15' })
  assert.equal(broken.draft, null)
  assert.deepEqual(Object.keys(broken.errors), ['limits'])
})

test('没采纳过也没有候选：按模板给出空白字段，可以直接手写', () => {
  const fields = draft.draftFields('appearance', [null])
  assert.deepEqual(plain(fields.map(item => item.key)), ['summary', 'age_range', 'build', 'hair', 'eyes', 'clothing', 'features'])
  const drafts = draft.draftsFrom('appearance', fields, null)
  assert.equal(draft.isDraftEmpty('appearance', fields, drafts), true)

  const written = { ...drafts, summary: '  短发，总穿一件旧风衣  ', features: '左耳有颗痣\n\n' }
  assert.equal(draft.isDraftEmpty('appearance', fields, written), false)
  const parsed = draft.parseDrafts('appearance', fields, written)
  assert.deepEqual(plain(parsed.content), { summary: '短发，总穿一件旧风衣', age_range: '', build: '', hair: '', eyes: '', clothing: '', features: ['左耳有颗痣'] })
})

test('结构化步骤：预填的默认值不算内容；JSON 写坏时标出字段', () => {
  const fields = draft.draftFields('speaking_style', [null])
  const drafts = draft.draftsFrom('speaking_style', fields, null)
  assert.match(drafts.limits, /"stranger"/)
  assert.equal(draft.isDraftEmpty('speaking_style', fields, drafts), true, '只有默认上限时仍算空白')

  const tone = draft.draftFields('tone', [null])
  assert.equal(draft.isDraftEmpty('tone', tone, draft.draftsFrom('tone', tone, null)), true)

  const broken = draft.parseDrafts('speaking_style', fields, { ...drafts, tone: '淡淡的', limits: '{ "stranger": [15, 3' })
  assert.equal(broken.content, null)
  assert.deepEqual(Object.keys(broken.errors), ['limits'])

  // JSON 字段清空时退回模板空值，而不是提交空串
  const rhythm = draft.draftFields('rhythm', [null])
  assert.deepEqual(plain(draft.parseDrafts('rhythm', rhythm, { activities: '' }).content), { activities: [] })
})

test('字段集合：模板在前，候选里多出来的键在后；模板说文字但值装不下时退回 JSON', () => {
  const fields = draft.draftFields('places', [{ places: [], weather: { kinds: ['clear'] }, extra_hint: '新字段' }, { seasons: [{ name: '春', months: [3] }] }])
  const keys = fields.map(item => item.key)
  assert.deepEqual(plain(keys.slice(0, 5)), ['places', 'geography', 'seasons', 'weather', 'physics'])
  assert.equal(keys.at(-1), 'extra_hint')
  assert.equal(fields.find(item => item.key === 'extra_hint').kind, 'text')

  const odd = draft.draftFields('appearance', [{ summary: '一句话', features: [{ text: '对象形式' }] }])
  assert.equal(odd.find(item => item.key === 'features').kind, 'json')
})

test('改动判断：空白差异、列表空行、JSON 缩进都不算改过；真改了才算', () => {
  const content = { background: '在海边长大', past: ['做过编辑'], motivation: '', undetermined: [] }
  const fields = draft.draftFields('history', [content])
  const base = draft.draftsFrom('history', fields, content)
  assert.equal(draft.sameDrafts(fields, base, { ...base, background: '在海边长大  ', past: '做过编辑\n' }), true)
  assert.equal(draft.sameDrafts(fields, base, { ...base, background: '在山里长大' }), false)

  const style = draft.draftFields('speaking_style', [null])
  const a = draft.draftsFrom('speaking_style', style, null)
  assert.equal(draft.sameDrafts(style, a, { ...a, limits: JSON.stringify(JSON.parse(a.limits)) }), true)
})

test('G40：第 6 版会话的空白模板是五档加别扭；第 1 版会话、已写成三档的内容不加', () => {
  const keys = fields => plain(fields.map(field => field.key))
  const v2 = draft.draftFields('tone', [], true)
  assert.deepEqual(keys(v2), ['band_reminders', 'tone_examples', 'avoid_prefer', 'tense'])
  const blank = draft.draftsFrom('tone', v2, null, true)
  assert.deepEqual(Object.keys(JSON.parse(blank.band_reminders)), ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance'])
  assert.deepEqual(JSON.parse(blank.tense), { reminder: '', limits: [40, 3] })
  assert.equal(draft.isDraftEmpty('tone', v2, blank), true, '别扭的默认上限不算内容')

  const style = draft.draftsFrom('speaking_style', draft.draftFields('speaking_style', [], true), null, true)
  assert.deepEqual(JSON.parse(style.limits).romantic_interest, [45, 5])
  assert.equal(draft.isDraftEmpty('speaking_style', draft.draftFields('speaking_style', [], true), style), true)

  assert.deepEqual(keys(draft.draftFields('tone', [], false)), ['band_reminders', 'tone_examples', 'avoid_prefer'])
  const v1Content = { band_reminders: { stranger: 'a', acquaintance: 'b', close: 'c' }, tone_examples: {}, avoid_prefer: [] }
  const mixed = draft.draftFields('tone', [v1Content], true)
  assert.deepEqual(keys(mixed), ['band_reminders', 'tone_examples', 'avoid_prefer'], '第 1 版的语气不加别扭一行')
  const parsed = draft.parseDrafts('tone', mixed, draft.draftsFrom('tone', mixed, { band_reminders: v1Content.band_reminders }, true), true)
  assert.deepEqual(plain(Object.keys(parsed.content.tone_examples)), ['stranger', 'acquaintance', 'close'], '三档内容缺的字段补成三档空值，不补五档')
})
