/**
 * 工坊结构化字段表单（v1.1.2「不能指望用户手写 JSON」）的纯函数：引用表、前端校验、季节改名跟随。
 * 规则对照后端 backend/app/generation_schema.py 的各步骤校验器。与 generation-draft.test.mjs 一样转成 CommonJS 跑。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

async function load(file) {
  const source = await readFile(new URL(`../src/utils/${file}`, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
  const module = { exports: {} }
  vm.runInNewContext(outputText, { module, exports: module.exports, require: () => ({}), Object, Array, String, Number, JSON, Set, Date, Math }, { filename: file })
  return module.exports
}

const forms = await load('generationForms.ts')
const draft = await load('generationDraft.ts')
const polish = await load('peoplePolish.ts')

test('D14：GENERATION_PERSON_INVENTED 指出哪个人、哪一项超出了用户写的内容', () => {
  const people = [{ name: '阿姨' }, { name: '小林' }]
  const texts = polish.describeInvented([
    { field: 'people[0].relation' }, { field: 'people[1].traits[2]' }, { field: 'people[2].name' },
    { field: 'people[1].name' }, { field: 'people[0].traits' }, { field: '$' }
  ], people)
  assert.deepEqual([...texts], [
    '第 1 个人「阿姨」的关系超出了你写的内容。',
    '第 2 个人「小林」的第 3 条特点超出了你写的内容。',
    'AI 多写了第 3 个人，你没写过这个人。',
    '第 2 个人「小林」的名字被 AI 改了，名字要照你写的。',
    '第 1 个人「阿姨」的特点超出了你写的内容。',
    'AI 润色时加了你没写过的内容，这次没有采用。'
  ])
  assert.match(polish.POLISH_BLOCKED, /先写下身边的人/)
})
const plain = value => JSON.parse(JSON.stringify(value))

const REFS = {
  places: ['旧书店', '海堤'],
  seasons: ['春', '夏', '秋', '冬'],
  weatherKinds: ['clear', 'rain'],
  slots: forms.STANDARD_SLOTS.map(slot => ({ value: slot.id, label: slot.id }))
}
const activity = (patch = {}) => ({ material: '开店，给绿萝浇水', place: '旧书店', slots: ['forenoon'], share_value: 0.3, tier_floor: 'stranger', provenance: 'inferred', ...patch })
const pairs = n => Array.from({ length: n }, (_, i) => ({ avoid: `不要${i}`, prefer: `要${i}` }))
const bands = value => ({ stranger: value, acquaintance: value, close: value })

test('第 5 步：三档提醒必填、范例每档 3–6 条、avoid_prefer 5–12 组，问题写清数量', () => {
  const good = { band_reminders: bands('简短一点'), tone_examples: bands(['一', '二', '三']), avoid_prefer: pairs(5) }
  assert.deepEqual(plain(forms.contentProblems('tone', ['band_reminders', 'tone_examples', 'avoid_prefer'], good, REFS)), {})

  const few = forms.fieldProblems('tone', 'avoid_prefer', { avoid_prefer: pairs(3) }, REFS)
  assert.match(few.join(), /需要 5–12 组，现在 3 组/)
  const blank = forms.fieldProblems('tone', 'avoid_prefer', { avoid_prefer: [...pairs(4), { avoid: '我听着，你往下讲', prefer: '' }] }, REFS)
  assert.match(blank.join(), /第 5 组的「要这样说」没填/)

  const examples = forms.fieldProblems('tone', 'tone_examples', { tone_examples: { ...bands(['一', '二', '三']), close: ['只有一条'] } }, REFS)
  assert.match(examples.join(), /亲近的范例需要 3–6 条，现在 1 条/)
  const long = forms.fieldProblems('tone', 'tone_examples', { tone_examples: bands(['一', '二', '长'.repeat(121)]) }, REFS)
  assert.match(long.join(), /超过 120 字/)
  assert.match(forms.fieldProblems('tone', 'band_reminders', { band_reminders: { ...bands('x'), acquaintance: ' ' } }, REFS).join(), /熟人的提醒没填/)
})

test('第 4 步上限：每档两个整数，字数 1–200、条数 1–8', () => {
  assert.deepEqual(plain(forms.fieldProblems('speaking_style', 'limits', { limits: { stranger: [15, 3], acquaintance: [30, 3], close: [45, 4] } }, REFS)), [])
  const bad = forms.fieldProblems('speaking_style', 'limits', { limits: { stranger: [0, 3], acquaintance: [30, 9], close: [45] } }, REFS)
  assert.equal(bad.length, 3)
})

test('第 6 步：地点名不重复、季节覆盖 12 个月且不重叠、每季天气比例大于 0', () => {
  const places = [{ name: '旧书店', kind: 'public', provenance: 'declared' }, { name: '旧书店', kind: 'public', provenance: 'declared' }]
  assert.match(forms.fieldProblems('places', 'places', { places }, REFS).join(), /地点名称「旧书店」重复了/)
  assert.match(forms.fieldProblems('places', 'places', { places: [] }, REFS).join(), /地点需要 1–40 个，现在 0 个/)

  const seasons = [{ name: '春', months: [3, 4, 5] }, { name: '夏', months: [5, 6, 7, 8] }]
  const seasonText = forms.fieldProblems('places', 'seasons', { seasons }, REFS).join()
  assert.match(seasonText, /还没归到任何季节：9、10、11、12、1、2 月|还没归到任何季节：1、2、9、10、11、12 月/)
  assert.match(seasonText, /同时属于两个季节：5 月/)

  const weather = { kinds: ['clear', 'rain'], seasonal_weights: { 春: { clear: 1 }, 夏: { clear: 0, rain: 0 }, 秋: { rain: 2 }, 冬: { clear: 1 }, 旧季: { clear: 1 } } }
  const weatherText = forms.fieldProblems('places', 'weather', { weather }, REFS).join()
  assert.match(weatherText, /「夏」的天气比例全是 0/)
  assert.match(weatherText, /已经不存在的季节：旧季/)

  // physics 是对象列表，季节只能引用已有的
  const physics = forms.fieldProblems('places', 'physics', { physics: [{ fact: '' }, { fact: '台风天不开店', seasons: ['雨季'] }] }, REFS).join()
  assert.match(physics, /第 1 条物理约束没填/)
  assert.match(physics, /季节「雨季」不在已采纳的内容里/)
})

test('活动：地点和时段只能引用已采纳的；写了「一整天」就要占满时段；数量 1–60', () => {
  assert.deepEqual(plain(forms.fieldProblems('rhythm', 'activities', { activities: [activity()] }, REFS)), [])
  const text = forms.fieldProblems('rhythm', 'activities', { activities: [activity({ place: '图书馆', slots: [] }), activity({ material: '在店里待了一整天', duration_slots: 1 })] }, REFS).join()
  assert.match(text, /活动第 1 条的地点「图书馆」不在已采纳的内容里/)
  assert.match(text, /活动第 1 条还没选时段/)
  assert.match(text, /活动第 2 条写了「一整天」，但只占 1 个时段/)
  assert.match(forms.fieldProblems('rhythm', 'activities', { activities: [] }, REFS).join(), /需要 1–60 条/)
  // 不允许的写法：同后端 _UNSAFE
  assert.match(forms.fieldProblems('rhythm', 'activities', { activities: [activity({ material: '打开 C:\\Users\\a.txt 看' })] }, REFS).join(), /不允许的写法/)
})

test('第 8 步：节日日期四种写法、每个节日 1–10 条活动；特殊时期用相对日期就要起算日', () => {
  const festival = { name: '中秋', provenance: 'inferred', calendar: { type: 'fixed_gregorian', month: 2, day: 30 }, inject: [] }
  const text = forms.fieldProblems('festivals', 'festivals', { festivals: [festival] }, REFS).join()
  assert.match(text, /第 1 个节日的日期不存在/)
  assert.match(text, /第 1 个节日的活动需要 1–10 条，现在 0 条/)
  const ok = { ...festival, calendar: { type: 'nth_weekday', month: 5, weekday: 7, nth: 2 }, inject: [activity()] }
  assert.deepEqual(plain(forms.fieldProblems('festivals', 'festivals', { festivals: [ok] }, REFS)), [])

  const period = { name: '开学前', day_kind: 'event_prep', offset: [-3, 0], activities: [activity()] }
  assert.match(forms.fieldProblems('festivals', 'anchor', { special_periods: [period] }, REFS).join(), /需要填起算日/)
  assert.deepEqual(plain(forms.fieldProblems('festivals', 'anchor', { special_periods: [period], anchor: { month: 9, day: 1 } }, REFS)), [])
  assert.match(forms.fieldProblems('festivals', 'anchor', { special_periods: [], anchor: { month: 9, day: 1 } }, REFS).join(), /起算日要清空/)
  assert.match(forms.fieldProblems('festivals', 'special_periods', { special_periods: [{ ...period, offset: [2, -2] }] }, REFS).join(), /开始偏移大于结束偏移/)
})

test('D12：特殊时期开始晚于结束是跨年，前端校验放行；日期写成「次年」', async () => {
  const winter = { name: '寒假', day_kind: 'holiday', calendar: { start: { month: 12, day: 20 }, end: { month: 2, day: 15 } }, activities: [activity()] }
  assert.deepEqual(plain(forms.fieldProblems('festivals', 'special_periods', { special_periods: [winter] }, REFS)), [])
  assert.equal(forms.isCrossYear(winter.calendar), true)
  assert.equal(forms.isCrossYear({ start: { month: 7, day: 20 }, end: { month: 8, day: 31 } }), false)
  assert.equal(forms.isCrossYear({ start: { month: 3, day: 1 }, end: { month: 3, day: 1 } }), false)
  assert.equal(forms.isCrossYear({}), false)
  // 不存在的日期仍然报错
  const bad = { ...winter, calendar: { start: { month: 2, day: 30 }, end: { month: 1, day: 5 } } }
  assert.match(forms.fieldProblems('festivals', 'special_periods', { special_periods: [bad] }, REFS).join(), /日期不存在/)

  const source = await readFile(new URL('../src/components/studio/generation/labels.ts', import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
  const module = { exports: {} }
  vm.runInNewContext(outputText, { module, exports: module.exports, require: () => ({}), Object, Array, String, Number, JSON }, { filename: 'labels.ts' })
  const { displayValue } = module.exports
  assert.equal(displayValue(winter.calendar), '12 月 20 日 – 次年 2 月 15 日')
  assert.equal(displayValue({ start: { month: 7, day: 20 }, end: { month: 8, day: 31 } }), '7 月 20 日 – 8 月 31 日')
  assert.equal(displayValue({ month: 9, day: 1 }), '9 月 1 日')
  // 节日日期带 type，不当成单独一天
  assert.equal(displayValue({ type: 'fixed_gregorian', month: 1, day: 1 }), '类型：每年固定一天；月：1；日：1')
})

test('引用表：第 6 步用自己的季节，第 7 步用已采纳的地点和标准时段，自定义时段按名字引用', () => {
  const steps = [
    { step: 'places', content: { places: [{ name: '旧书店' }, { name: '' }], seasons: [{ name: '春' }], weather: { kinds: ['clear'] } } },
    { step: 'rhythm', content: null }
  ]
  const own = { seasons: [{ name: '雨季' }] }
  assert.deepEqual(plain(forms.worldRefsFor('places', steps, own).seasons), ['雨季'])
  const rhythm = forms.worldRefsFor('rhythm', steps, { activities: [] })
  assert.deepEqual(plain(rhythm.places), ['旧书店'])
  assert.deepEqual(plain(rhythm.weatherKinds), ['clear'])
  assert.equal(rhythm.slots.length, 7)
  assert.equal(rhythm.slots[0].value, 'early')
  const custom = forms.worldRefsFor('rhythm', steps, { slots: [{ name: '早班', start: '06:00', end: '14:00' }, { name: '晚班', start: '14:00', end: '06:00' }] })
  assert.deepEqual(plain(custom.slots.map(slot => slot.value)), ['早班', '晚班'])
})

test('改季节名时天气比例按位置跟着改名', () => {
  const weather = { kinds: ['clear'], seasonal_weights: { 春: { clear: 1 }, 夏: { clear: 2 } } }
  const next = forms.renameSeasonWeights(weather, [{ name: '春' }, { name: '夏' }], [{ name: '春天' }, { name: '夏' }])
  assert.deepEqual(plain(next.seasonal_weights), { 春天: { clear: 1 }, 夏: { clear: 2 } })
  // 数量变了（增删季节）就不按位置猜
  assert.deepEqual(plain(forms.renameSeasonWeights(weather, [{ name: '春' }], [{ name: '春' }, { name: '冬' }]).seasonal_weights), plain(weather.seasonal_weights))
})

test('编辑区模板：physics 改成对象列表，节日一步多了可空的起算日；宽松读回跳过写坏的字段', () => {
  const places = draft.draftFields('places', [null])
  assert.equal(places.find(field => field.key === 'physics').kind, 'json')
  const festivals = draft.draftFields('festivals', [null])
  assert.deepEqual(plain(festivals.map(field => field.key)), ['festivals', 'special_periods', 'anchor'])
  const blank = draft.draftsFrom('festivals', festivals, null)
  assert.equal(blank.anchor, '', '起算日空着')
  assert.equal(draft.isDraftEmpty('festivals', festivals, blank), true)
  assert.equal('anchor' in plain(draft.parseDrafts('festivals', festivals, blank).content), false, '空的起算日不提交')

  const loose = draft.looseContent(places, { ...draft.draftsFrom('places', places, null), seasons: '[{"name":"春"', geography: '{"description":"海边"}' })
  assert.equal('seasons' in loose, false)
  assert.deepEqual(plain(loose.geography), { description: '海边' })
})

// ---------------------------------------------------------------- G40（D29 第 2 版说话方式）

const V2 = { ...REFS, voiceV2: true }
const BANDS5 = ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance']
const per = value => Object.fromEntries(BANDS5.map(band => [band, value(band)]))
const SAMPLES = {
  stranger: ['你好', '嗯，收到', '我看看', '有事吗'],
  acquaintance: ['刚下班', '行吧', '明天再说', '今天有点忙'],
  close: ['你吃了没', '今天好冷', '猫又踩键盘了', '我刚想起一件事'],
  romantic_interest: ['你怎么突然说这个', '我才没有等你', '今天风挺大的', '你还没回我'],
  confirmed_romance: ['嗯，我也想你', '今天想多陪你', '下次一起吃饭', '你在就行']
}
const toneV2 = () => ({
  band_reminders: per(() => '自然一点'),
  tone_examples: per(band => [...SAMPLES[band]]),
  avoid_prefer: [{ avoid: '祝你开心', prefer: '今天还行吗' }, { avoid: '多喝热水', prefer: '早点睡' }, { avoid: '加油哦', prefer: '慢慢来' }],
  tense: { reminder: '还在别扭，别把人推开。', limits: [40, 3] }
})

test('G40：五档的档位与中文名；内容是几档看内容本身，空的时候看会话版本', () => {
  assert.deepEqual([...forms.VOICE_BANDS_V2], BANDS5)
  assert.deepEqual(BANDS5.map(band => forms.BAND_LABELS[band]), ['陌生', '熟人', '亲近', '动心', '恋人'])
  assert.equal(forms.TENSE_LABEL, '别扭')
  assert.equal(forms.bandsOf({ stranger: 'a', close: 'b' }, true), forms.BANDS, '已写成三档的不改成五档')
  assert.equal(forms.bandsOf({ romantic_interest: 'x' }, false), forms.VOICE_BANDS_V2)
  assert.equal(forms.bandsOf({}, true), forms.VOICE_BANDS_V2)
  assert.equal(forms.bandsOf(null, false), forms.BANDS)
  assert.deepEqual([...forms.BANDS], ['stranger', 'acquaintance', 'close'], '活动的关系门槛仍是三档')
})

test('G40：第 2 版上限要五档齐全；第 1 版三档照旧', () => {
  const limits5 = per(() => [30, 3])
  assert.deepEqual([...forms.fieldProblems('speaking_style', 'limits', { limits: limits5 }, V2)], [])
  const missing = forms.fieldProblems('speaking_style', 'limits', { limits: {} }, V2)
  assert.ok(missing.some(text => text.includes('动心')) && missing.some(text => text.includes('恋人')))
  assert.deepEqual([...forms.fieldProblems('speaking_style', 'limits', { limits: { stranger: [15, 3], acquaintance: [30, 3], close: [45, 4] } }, V2)], [])
})

test('G40：第 2 版语气按后端 schema_v2 校验：提醒 ≤25、范例 4–6 句 ≤25 字、一半以上不带 ! ~、各档不重复、别扭一行', () => {
  const content = toneV2()
  for (const key of ['band_reminders', 'tone_examples', 'avoid_prefer', 'tense']) {
    assert.deepEqual([...forms.fieldProblems('tone', key, content, V2)], [], key)
  }
  // 内容带 tense 就按第 2 版，哪怕会话版本没传
  assert.deepEqual([...forms.fieldProblems('tone', 'avoid_prefer', content, REFS)], [], '第 2 版 3 组就够')

  const long = { ...content, band_reminders: { ...content.band_reminders, close: '长'.repeat(26) } }
  assert.match(forms.fieldProblems('tone', 'band_reminders', long, V2).join(), /亲近的提醒超过 25 字/)

  const loud = { ...content, tone_examples: { ...content.tone_examples, close: ['好呀!', '来啦~', '走吧！', '嗯'] } }
  assert.match(forms.fieldProblems('tone', 'tone_examples', loud, V2).join(), /亲近的范例里带「!」「~」的太多/)

  const dup = { ...content, tone_examples: { ...content.tone_examples, confirmed_romance: ['你好', '嗯，我也想你', '下次一起吃饭', '你在就行'] } }
  assert.match(forms.fieldProblems('tone', 'tone_examples', dup, V2).join(), /「你好」同时出现在陌生和恋人/)

  const short = { ...content, tone_examples: { ...content.tone_examples, stranger: ['你好', '嗯'] } }
  assert.match(forms.fieldProblems('tone', 'tone_examples', short, V2).join(), /陌生的范例需要 4–6 条/)

  const tense = { ...content, tense: { reminder: '', limits: [0, 9] } }
  const problems = forms.fieldProblems('tone', 'tense', tense, V2).join()
  assert.match(problems, /别扭时的提醒没填/)
  assert.match(problems, /别扭时的每条字数要填 1–200/)
  assert.match(problems, /别扭时的最多条数要填 1–8/)
})

test('G40：第 1 版语气（没有 tense、三档）仍按旧规则：提醒 ≤200、范例 3–6 句、5–12 组', () => {
  const v1 = {
    band_reminders: { stranger: '长'.repeat(150), acquaintance: 'a', close: 'b' },
    tone_examples: { stranger: ['一', '二', '三'], acquaintance: ['四', '五', '六'], close: ['七', '八', '九!'] },
    avoid_prefer: [{ avoid: 'a', prefer: 'b' }, { avoid: 'c', prefer: 'd' }, { avoid: 'e', prefer: 'f' }]
  }
  assert.deepEqual([...forms.fieldProblems('tone', 'band_reminders', v1, V2)], [], '三档内容即使在第 6 版会话里也按第 1 版')
  assert.deepEqual([...forms.fieldProblems('tone', 'tone_examples', v1, REFS)], [])
  assert.match(forms.fieldProblems('tone', 'avoid_prefer', v1, REFS).join(), /需要 5–12 组/)
})

test('G40：升级说话方式的新旧对照——五档加别扭；旧版没有的动心、恋人注明用亲近的', async () => {
  const source = await readFile(new URL('../src/utils/voiceUpgrade.ts', import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
  const module = { exports: {} }
  vm.runInNewContext(outputText, { module, exports: module.exports, require: () => forms, Object, Array, String, Number, JSON }, { filename: 'voiceUpgrade.ts' })
  const upgrade = module.exports

  const oldVoice = {
    band_reminders: { stranger: '客气', acquaintance: '轻松', close: '随意' },
    limits: { stranger: [25, 2], acquaintance: [50, 3], close: [100, 5] },
    tone_examples: { stranger: ['你好'], acquaintance: [], close: ['想你'] }
  }
  const newVoice = {
    band_reminders: { stranger: 'a', acquaintance: 'b', close: 'c', romantic_interest: 'd', confirmed_romance: 'e' },
    limits: { stranger: [15, 2], acquaintance: [30, 3], close: [45, 4], romantic_interest: [45, 5], confirmed_romance: [45, 4] },
    tone_examples: { romantic_interest: ['才没有', '你说呢'] },
    tense: { reminder: '别推开人', limits: [40, 3] },
    avoid_prefer: [{ avoid: 'x', prefer: 'y' }]
  }
  const rows = plain(upgrade.voiceCompareRows(oldVoice, newVoice))
  assert.deepEqual(rows.map(row => row.band), ['陌生', '熟人', '亲近', '动心', '恋人', '别扭'])
  assert.equal(rows[0].oldLimit, '25 字 × 2 条')
  assert.equal(rows[0].newLimit, '15 字 × 2 条')
  assert.equal(rows[1].oldExamples, '没有范例')
  assert.equal(rows[3].oldReminder, '随意（没有这一档，用亲近的）')
  assert.equal(rows[3].oldLimit, '100 字 × 5 条', '借用说明只在提醒那一行写一次')
  assert.equal(rows[3].newExamples, '才没有 / 你说呢')
  assert.equal(rows[5].newReminder, '别推开人')
  assert.equal(rows[5].newLimit, '40 字 × 3 条（和当前档取较小）')
  assert.equal(upgrade.limitText('坏的'), '—')
  assert.equal(upgrade.avoidPreferCount(newVoice), 1)
  assert.equal(upgrade.avoidPreferCount(oldVoice), 0)
})
