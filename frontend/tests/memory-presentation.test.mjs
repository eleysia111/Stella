/**
 * G31 去代码化与微故事：记忆页、认知页的文案纯函数。
 * 与 proactive-status.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑。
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

const time = await load('utils/time.ts')
const memory = await load('utils/memoryPresentation.ts', { '@/utils/time': time })
const cognition = await load('utils/cognitionPresentation.ts', { '@/utils/time': time })
const plain = value => JSON.parse(JSON.stringify(value))
const ENGLISH_KEY = /[a-z]+_[a-z_]+|\{|\}|turn:/

test('Q21 情景：有微故事只显示微故事；没有时显示前两句摘录，按 narrative_status 标正在整理 / 摘录', () => {
  assert.deepEqual(plain(memory.episodeText({ summary: 'a；b', narrative: '  她记得那天下雨。 ' })),
    { text: '她记得那天下雨。', state: 'narrative', isExcerpt: false })
  // K44 之前没有 narrative_status：算正在整理
  assert.deepEqual(plain(memory.episodeText({ summary: 'a；b', narrative: null })), { text: 'a。b。', state: 'organizing', isExcerpt: true })
  assert.equal(memory.episodeText({ summary: 'x', narrative: '   ', narrative_status: 'pending' }).state, 'organizing')
  assert.equal(memory.episodeText({ summary: 'x', narrative: null, narrative_status: 'running' }).state, 'organizing')
  assert.equal(memory.episodeText({ summary: 'x', narrative: null, narrative_status: 'failed' }).state, 'excerpt')
  // 溯源里的情景可能没有 narrative 字段（后端还没下发）
  assert.equal(memory.episodeText({ summary: '[sticker media_unavailable=a] 好' }).text, '[表情互动] 好。')
  assert.equal(memory.episodeStateLabel('organizing'), '正在整理')
  assert.equal(memory.episodeStateLabel('excerpt'), '摘录')
  assert.equal(memory.episodeStateLabel('narrative'), null)
})

test('Q21 摘录：最多两句，「；」拼接改成句号，截断加省略号；不自己去重；原始消息保留整段', () => {
  const summary = '我这里快冷成北极了；那你多穿点！明天还降温吗？降到零下了；好吧'
  assert.equal(memory.excerptSentences(summary), '我这里快冷成北极了。那你多穿点！……')
  assert.equal(memory.excerptSentences('只有一句'), '只有一句。')
  assert.equal(memory.excerptSentences('第一句。第二句。'), '第一句。第二句。')
  assert.equal(memory.excerptSentences('同一句；同一句；第三句'), '同一句。同一句……')
  assert.equal(memory.excerptSentences('  '), '')
  assert.equal(memory.excerptSentences('；；'), '；；')
  assert.equal(memory.episodeRawText({ summary: ` ${summary} ` }), summary)
})

test('记忆卡片：标题是正文开头时只显示一次；微故事作主文案，原文退到原始摘录', () => {
  const same = memory.memoryCardText({ title: '今天去了海边', content: '今天去了海边', metadata: {} })
  assert.equal(same.heading, null)
  assert.equal(same.body, '今天去了海边')
  assert.equal(same.isNarrative, false)
  assert.equal(same.rawExcerpt, null)

  const truncated = memory.memoryCardText({ title: '一二三四…', content: '一二三四五六七八', metadata: {} })
  assert.equal(truncated.heading, null, '后端用正文前 80 字作标题，截断的也算重复')

  const titled = memory.memoryCardText({ title: '搬家', content: '她说下个月搬到杭州', metadata: {} })
  assert.equal(titled.heading, '搬家')

  const story = memory.memoryCardText({
    title: '用户：在吗；用户：在吗', content: '用户：在吗；用户：在吗',
    metadata: { consolidation: { narrative: '他连着问了两次在不在。', narrative_status: 'generated' } }
  })
  assert.equal(story.isNarrative, true)
  assert.equal(story.body, '他连着问了两次在不在。')
  assert.equal(story.rawExcerpt, '用户：在吗；用户：在吗')

  const timeout = memory.memoryCardText({ title: 'x', content: 'x', metadata: { consolidation: { narrative: '半截', narrative_status: 'timeout' } } })
  assert.equal(timeout.isNarrative, false, '超时的微故事不算')
})

test('来源与生命周期全部中文，不认识的值不露英文', () => {
  const cases = {
    user_message: '聊天记录',
    'stella.consolidation': '情景整合',
    'stella.promotion': '记忆晋升',
    'stella.episode_promotion': '记忆晋升',
    desktop_user: '手动录入',
    'gpt-4o-mini': '自动整理',
    'stella.belief/1': '自动整理'
  }
  for (const [source, label] of Object.entries(cases)) {
    assert.equal(memory.sourceTypeLabel({ provenance: { extracted_by: source } }), label, source)
  }
  assert.equal(memory.sourceTypeLabel({ provenance: { extracted_by: 'x' }, metadata: { promotion: {} } }), '记忆晋升')
  assert.equal(memory.lifecycleLabel('active'), '生效中')
  assert.equal(memory.lifecycleLabel('superseded'), '已被更新')
  assert.equal(memory.lifecycleLabel('hot'), '状态未知')
  assert.equal(memory.lifecycleLabel(undefined), '未记录')
  assert.equal(memory.layerLabel('episodic'), '情景')
  assert.equal(memory.layerLabel('weird'), '其他')
})

test('全层管理默认不含事件层；勾选后显式带上 event 和其余全部层（K37 标记的 turn 事件只在含 event 时返回）', () => {
  const layers = plain(memory.memoryListLayers(false))
  assert.ok(!layers.includes('event'))
  for (const layer of ['episodic', 'semantic', 'belief']) assert.ok(layers.includes(layer))
  const all = plain(memory.memoryListLayers(true))
  assert.ok(all.includes('event'))
  assert.deepEqual([...all].sort(), ['belief', 'core_profile', 'episodic', 'event', 'procedural', 'semantic', 'session'])
})

test('机器 ID 只进技术信息', () => {
  const rows = plain(memory.memoryTechnicalRows({
    id: 'mem-1', layer: 'semantic', lifecycle: 'active',
    provenance: { source_event_id: 'turn:20ebef', extracted_by: 'stella.consolidation', evidence_ids: ['e1', 'e2'] },
    metadata: { consolidation: { model: 'm-1' } }
  }))
  assert.deepEqual(rows.map(row => row.label), ['记忆 ID', '来源事件 ID', '提取方式', '证据事件', '层', '生命周期', '微故事模型'])
  assert.equal(rows[1].value, 'turn:20ebef')
})

test('信念：provenance 等机器字段不上卡片，formed_at 写成「形成于 12/03 17:32」（上海时间）', () => {
  const side = plain(cognition.beliefSide({
    stance: '她觉得你那边挺暖和',
    confidence: 0.72,
    evidence_ids: ['turn:a', 'turn:b'],
    formed_at: '2026-12-03T09:32:20Z',
    provenance: { schema: 'stella.belief/1', candidate_fingerprint: 'abc', source_event_id: 'turn:a' }
  }))
  assert.equal(side.stance, '她觉得你那边挺暖和')
  assert.equal(side.confidence, 0.72)
  assert.equal(side.evidenceCount, 2)
  assert.equal(side.formedLabel, '形成于 12/03 17:32')
  assert.deepEqual(side.extras, [])

  const legacy = plain(cognition.beliefSide({ time_preference: '白天工作', 偏好: ['猫', '咖啡'] }))
  assert.deepEqual(legacy.extras, ['白天工作', '偏好：猫、咖啡'])
  for (const text of legacy.extras) assert.doesNotMatch(text, ENGLISH_KEY)
})

test('信念历史：去掉 previous stance 前缀，与「最初」相同就不再显示', () => {
  assert.equal(cognition.beliefHistoryText('previous stance: 天气暖和', '天气暖和'), null)
  assert.equal(cognition.beliefHistoryText('previous stance: 天气暖和', '别的'), '天气暖和')
  // K45 之后不带前缀，原样显示
  assert.equal(cognition.beliefHistoryText('天气暖和', '别的'), '天气暖和')
  assert.equal(cognition.beliefHistoryText('天气暖和', '天气暖和'), null)
  assert.equal(cognition.beliefHistoryText('Previous Stance：  ', null), null)
  assert.equal(cognition.beliefHistoryText('近期活动集中在白天', null), '近期活动集中在白天')
  assert.equal(cognition.beliefHistoryText(null, null), null)
})

test('事实值是对象或列表时写成自然文字，不打印 JSON', () => {
  assert.equal(cognition.naturalValueText('编程'), '编程')
  assert.equal(cognition.naturalValueText(['猫', '狗']), '猫、狗')
  assert.equal(cognition.naturalValueText({ city: '杭州', district: '西湖区' }), '杭州，西湖区')
  assert.equal(cognition.naturalValueText({ 城市: '杭州', since: 2024 }), '城市：杭州，2024')
  assert.equal(cognition.naturalValueText({ items: [{ name: '猫' }, { name: '狗' }], source_event_id: 'turn:x' }), '猫、狗')
  assert.equal(cognition.naturalValueText(true), '是')
  assert.equal(cognition.naturalValueText(null), '')
  assert.doesNotMatch(cognition.naturalValueText({ a: { b: { c: 'd' } } }), /[{}]/)
})

test('v1.2 G36 回填进度：已整理 = generated + failed；按 rate_per_hour 估算剩余时间，没有速度不写时间', () => {
  assert.equal(memory.backfillProgressText({ pending: 0, generated: 5, failed: 1, rate_per_hour: 3 }), null)
  assert.equal(memory.backfillProgressText({ pending: 45, generated: 20, failed: 1, rate_per_hour: 108 }),
    '已整理 21 / 66 条，Stella 开着时会继续整理，大约还要 25 分钟')
  assert.equal(memory.backfillProgressText({ pending: 45, generated: 20, failed: 1, rate_per_hour: 0 }),
    '已整理 21 / 66 条，Stella 开着时会继续整理')
  assert.equal(memory.backfillProgressText({ pending: 45, generated: 20, failed: 1 }), '已整理 21 / 66 条，Stella 开着时会继续整理')
  assert.equal(memory.backfillProgressText({ pending: 1, generated: 0, failed: 0, rate_per_hour: 600 }),
    '已整理 0 / 1 条，Stella 开着时会继续整理，大约还要 1 分钟')
  assert.equal(memory.backfillProgressText({ pending: 120, generated: 0, failed: 0, rate_per_hour: 40 }),
    '已整理 0 / 120 条，Stella 开着时会继续整理，大约还要 3 小时 0 分钟')
})

test('v1.2 G36 回填暂停：只有 401 / 403 提示，写清原因与自动再试的时间（Asia/Shanghai）', () => {
  assert.equal(memory.backfillPauseText(null), null)
  assert.equal(memory.backfillPauseText({ reason: 'llm_http_429', retry_at: null }), null)
  const pause = memory.backfillPauseText({ reason: 'llm_http_403', retry_at: '2026-12-07T02:10:00Z' })
  assert.equal(pause.title, '整理暂停：模型供应商拒绝了请求')
  assert.match(pause.description, /没有权限（403）/)
  assert.match(pause.description, /10:10 会自动再试一次/)
  assert.match(memory.backfillPauseText({ reason: 'llm_http_401', retry_at: null }).description, /密钥无效（401）.*过一会儿会自动再试/)
})
