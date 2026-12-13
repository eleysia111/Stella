/**
 * 工坊生成链的结构化字段表单（v1.1.2 用户实机反馈「不能指望用户手写 JSON」）。
 *
 * 编辑区里结构化字段仍以 JSON 文本存在 Drafts 里（G8 / G13 的比较、草稿、采纳逻辑都不动），
 * 但用户看到的是表单：这里负责表单需要的引用表、新行默认值和提交前的前端校验。
 * 规则抄自后端 backend/app/generation_schema.py 各步骤的校验器，只做前置提示，最终以服务端为准。
 * 不依赖 Vue，契约测试直接转成 CommonJS 跑。
 */
import type { GenerationContent, GenerationStepName, GenerationStepView } from '@/api/roleGeneration'

/** 活动的关系门槛（tier_floor）仍是三档，和说话方式的档位无关 */
export const BANDS = ['stranger', 'acquaintance', 'close'] as const
/** D29：第 2 版说话方式（工坊 role-generation-v6）是五档，另有「别扭」叠加 */
export const VOICE_BANDS_V2 = [...BANDS, 'romantic_interest', 'confirmed_romance'] as const
export type Band = (typeof VOICE_BANDS_V2)[number]
export const BAND_LABELS: Record<Band, string> = {
  stranger: '陌生', acquaintance: '熟人', close: '亲近', romantic_interest: '动心', confirmed_romance: '恋人'
}
export const TENSE_LABEL = '别扭'
/** 工坊第 6 版提示词生成第 2 版说话方式（后端 generation_assembly：prompt_version 决定 voice_schema） */
export const VOICE_V2_PROMPT = 'role-generation-v6'
/** D29 §5 的生成参考值，只用作手写时的初始值 */
export const DEFAULT_LIMITS_V2: Record<Band, [number, number]> = {
  stranger: [15, 2], acquaintance: [30, 3], close: [45, 4], romantic_interest: [45, 5], confirmed_romance: [45, 4]
}
export const DEFAULT_TENSE_LIMITS: [number, number] = [40, 3]

/**
 * 一份按档位分的内容是几档：有「动心 / 恋人」键就是五档；只有前三档是第 1 版；
 * 空的或认不出的按会话版本（v2 为真时五档）。已采纳的第 1 版内容不会被悄悄改成五档。
 */
export function bandsOf(value: unknown, v2Default: boolean): readonly Band[] {
  const keys = Object.keys(asRecord(value))
  if (keys.some(key => key === 'romantic_interest' || key === 'confirmed_romance')) return VOICE_BANDS_V2
  if (keys.some(key => (BANDS as readonly string[]).includes(key))) return BANDS
  return v2Default ? VOICE_BANDS_V2 : BANDS
}

export const PLACE_KINDS = ['home', 'school', 'public', 'nature', 'other'] as const
export const PROVENANCE = ['declared', 'inferred'] as const
export const WEATHER_KINDS = ['clear', 'cloudy', 'rain', 'humid', 'wind', 'storm', 'snow', 'fog'] as const
export const DAY_KINDS = ['weekday', 'weekend', 'holiday', 'exam', 'event_day', 'event_prep', 'afterglow'] as const

/** B4 标准 7 时段（后端 notebook_time.SLOTS），作息步骤没自定义时段时用它 */
export const STANDARD_SLOTS = [
  { id: 'early', start: '05:30', end: '09:00' },
  { id: 'forenoon', start: '09:00', end: '12:00' },
  { id: 'noon', start: '12:00', end: '14:30' },
  { id: 'afternoon', start: '14:30', end: '17:30' },
  { id: 'evening', start: '17:30', end: '19:30' },
  { id: 'night', start: '19:30', end: '00:00' },
  { id: 'late', start: '00:00', end: '05:30' }
] as const

/** 数量与长度上限，界面提示和前端校验共用一份 */
export const LIMITS = {
  limitChars: [1, 200], limitSentences: [1, 8],
  bandReminder: 200,
  toneExamples: [3, 6], toneExample: 120,
  avoidPrefer: [5, 12], avoidPreferText: 200,
  // 第 2 版（D29 §5，后端 generation_schema.tone 的 schema_v2 分支）
  bandReminderV2: 25,
  toneExamplesV2: [4, 6], toneExampleV2: 25,
  avoidPreferV2: [3, 20],
  tenseReminder: 25,
  places: [1, 40], placeName: 50, placeDescription: 300, placeTags: 8, tag: 20,
  seasons: [1, 12], seasonName: 20, seasonNote: 200,
  weatherBlocks: 10, weatherBlock: 20,
  geography: 1000,
  physics: 20, physicsFact: 300, physicsForbid: 10, physicsForbidText: 30,
  activities: [1, 60], material: 200, activityTags: 8,
  festivals: 30, festivalName: 30, festivalNote: 300, inject: [1, 10], window: [0, 14],
  periods: 10, periodName: 30, periodActivities: [1, 20], offset: [-60, 60]
} as const

const FULL_DAY_WORDS = ['一整天', '整天', '一天', '全天', '整日', '一整日']
/** 同后端 _UNSAFE：模板标记、代码块、脚本、本机路径；以 # 开头的行会弄坏人设模板 */
const UNSAFE = /\{\{|\{%|\$\{|<%|```|<script|__import__|\beval\(|\bexec\(|file:\/\/|(?:^|[\s"'(（])(?:[A-Za-z]:[\\/]|\\\\|\/(?:etc|usr|home|var|tmp|Users|root|opt)\/)/i

// ---------------------------------------------------------------- 小工具

export const lines = (text: string): string[] => text.split('\n').map(line => line.trim()).filter(Boolean)
export const joinLines = (value: unknown): string => (Array.isArray(value) ? value.filter(item => typeof item === 'string').join('\n') : '')

export function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {}
}

export function asRows(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.map(asRecord) : []
}

export const str = (value: unknown): string => (typeof value === 'string' ? value : '')
export const strList = (value: unknown): string[] => (Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [])
export const num = (value: unknown): number | null => (typeof value === 'number' && Number.isFinite(value) ? value : null)

// ---------------------------------------------------------------- 引用表

export interface SlotRef {
  /** 提交时写进 slots 的值：标准时段用 id，自定义时段用名字（后端按 id 或名字解析） */
  value: string
  label: string
}

/** 活动、节日、物理约束能引用的东西：都来自已采纳的上游步骤，名字原样作为引用值 */
export interface WorldRefs {
  places: string[]
  seasons: string[]
  weatherKinds: string[]
  slots: SlotRef[]
  /** 这次会话按第 2 版说话方式生成（五档 + 别扭）；决定空表单的档位和校验规则 */
  voiceV2: boolean
}

const SLOT_LABELS: Record<string, string> = {
  early: '清晨', forenoon: '上午', noon: '中午', afternoon: '下午', evening: '傍晚', night: '晚上', late: '深夜'
}

function slotRefs(rhythm: GenerationContent | null | undefined): SlotRef[] {
  const custom = asRows(rhythm?.slots).filter(row => str(row.name).trim())
  if (!custom.length) return STANDARD_SLOTS.map(slot => ({ value: slot.id, label: `${SLOT_LABELS[slot.id]}（${slot.start}–${slot.end}）` }))
  return custom.map(row => ({ value: str(row.name).trim(), label: `${str(row.name).trim()}（${str(row.start)}–${str(row.end)}）` }))
}

/**
 * 当前步骤能引用的地点、季节、天气、时段。
 * - 第 6 步自己定义季节，天气权重引用的是同一份内容里的季节，所以传 own
 * - 第 7 步可以自定义时段（slots），活动引用它自己的时段
 * - 其余引用都来自已采纳的上游（第 6、7 步）
 */
export function worldRefsFor(step: GenerationStepName, steps: GenerationStepView[], own: GenerationContent | null, voiceV2 = false): WorldRefs {
  const accepted = (name: GenerationStepName) => steps.find(item => item.step === name)?.content ?? null
  const places = step === 'places' ? own : accepted('places')
  const rhythm = step === 'rhythm' ? own : accepted('rhythm')
  return {
    places: asRows(places?.places).map(row => str(row.name).trim()).filter(Boolean),
    seasons: asRows(places?.seasons).map(row => str(row.name).trim()).filter(Boolean),
    weatherKinds: strList(asRecord(places?.weather).kinds),
    slots: slotRefs(rhythm),
    voiceV2
  }
}

/** 语气这一步是不是第 2 版：内容里有 tense，或者提醒是五档；都没有时按会话版本 */
export function toneIsV2(content: GenerationContent | null | undefined, v2Default: boolean): boolean {
  if (content && 'tense' in content) return true
  return bandsOf(content?.band_reminders, v2Default) === VOICE_BANDS_V2
}

const EXCLAIM = /[!！~～]/

// ---------------------------------------------------------------- 新行默认值

export const newPlace = () => ({ name: '', kind: 'other', provenance: 'declared', description: '', tags: [] as string[] })
export const newSeason = () => ({ name: '', months: [] as number[] })
export const newPhysics = () => ({ fact: '', seasons: [] as string[], forbid: [] as string[] })
export const newActivity = () => ({
  material: '', place: '', slots: [] as string[], share_value: 0.5, tier_floor: 'stranger', provenance: 'declared', duration_slots: 1
})
export const newFestival = () => ({
  name: '', provenance: 'declared', calendar: { type: 'fixed_gregorian', month: 1, day: 1 }, window: { pre: 0, during: 1, post: 0 },
  optional: false, inject: [newActivity()]
})
export const newPeriod = () => ({
  name: '', day_kind: 'holiday', calendar: { start: { month: 7, day: 20 }, end: { month: 8, day: 31 } }, activities: [newActivity()]
})

// ---------------------------------------------------------------- 校验

type Problems = string[]

function checkText(problems: Problems, value: unknown, label: string, limit: number, { required = false } = {}) {
  const text = str(value)
  if (required && !text.trim()) problems.push(`${label}没填`)
  else if (text.length > limit) problems.push(`${label}超过 ${limit} 字（现在 ${text.length} 字）`)
  else if (text && (UNSAFE.test(text) || text.trimStart().startsWith('#') || text.includes('\n#'))) {
    problems.push(`${label}里有不允许的写法（代码、模板符号、文件路径或以 # 开头的行）`)
  }
}

function checkCount(problems: Problems, count: number, label: string, [low, high]: readonly [number, number], unit: string) {
  if (count < low || count > high) problems.push(`${label}需要 ${low}–${high} ${unit}，现在 ${count} ${unit}`)
}

function checkLines(problems: Problems, value: unknown, label: string, max: number, limit: number) {
  const items = strList(value)
  if (items.length > max) problems.push(`${label}最多 ${max} 条，现在 ${items.length} 条`)
  items.forEach((item, index) => checkText(problems, item, `${label}第 ${index + 1} 条`, limit))
}

function checkInt(problems: Problems, value: unknown, label: string, low: number, high: number) {
  const n = num(value)
  if (n === null || !Number.isInteger(n) || n < low || n > high) problems.push(`${label}要填 ${low}–${high} 的整数`)
}

function checkRange(problems: Problems, value: unknown, label: string, low: number, high: number) {
  const n = num(value)
  if (n === null || n < low || n > high) problems.push(`${label}要在 ${low}–${high} 之间`)
}

function checkUnique(problems: Problems, names: string[], label: string) {
  const seen = new Set<string>()
  for (const name of names.map(item => item.trim()).filter(Boolean)) {
    if (seen.has(name)) problems.push(`${label}「${name}」重复了`)
    seen.add(name)
  }
}

function checkRefs(problems: Problems, values: unknown, allowed: string[], label: string) {
  for (const value of strList(values)) if (!allowed.includes(value)) problems.push(`${label}「${value}」不在已采纳的内容里`)
}

const validDay = (month: unknown, day: unknown) => {
  const m = num(month)
  const d = num(day)
  if (m === null || d === null || !Number.isInteger(m) || !Number.isInteger(d) || m < 1 || m > 12 || d < 1) return false
  return d <= new Date(Date.UTC(2000, m, 0)).getUTCDate()
}

export function activityProblems(row: Record<string, unknown>, label: string, refs: WorldRefs): Problems {
  const problems: Problems = []
  checkText(problems, row.material, `${label}的内容`, LIMITS.material, { required: true })
  if (!str(row.place)) problems.push(`${label}还没选地点`)
  else checkRefs(problems, [row.place], refs.places, `${label}的地点`)
  const slots = strList(row.slots)
  if (!slots.length) problems.push(`${label}还没选时段`)
  checkRefs(problems, slots, refs.slots.map(slot => slot.value), `${label}的时段`)
  checkRange(problems, row.share_value, `${label}的分享价值`, 0, 1)
  checkInt(problems, row.duration_slots ?? 1, `${label}占用的时段数`, 1, refs.slots.length)
  checkRefs(problems, row.seasons, refs.seasons, `${label}的季节`)
  checkRefs(problems, row.weather_block, refs.weatherKinds, `${label}避开的天气`)
  checkLines(problems, row.tags, `${label}的标签`, LIMITS.activityTags, LIMITS.tag)
  const duration = num(row.duration_slots) ?? 1
  if (duration < refs.slots.length && FULL_DAY_WORDS.some(word => str(row.material).includes(word))) {
    problems.push(`${label}写了「一整天」，但只占 ${duration} 个时段；改写内容或把占用时段数改成 ${refs.slots.length}`)
  }
  return problems
}

function activitiesProblems(value: unknown, label: string, count: readonly [number, number], refs: WorldRefs): Problems {
  const rows = asRows(value)
  const problems: Problems = []
  checkCount(problems, rows.length, label, count, '条')
  rows.forEach((row, index) => problems.push(...activityProblems(row, `${label}第 ${index + 1} 条`, refs)))
  return problems
}

function calendarProblems(value: unknown, label: string): Problems {
  const calendar = asRecord(value)
  const problems: Problems = []
  switch (calendar.type) {
    case 'fixed_gregorian':
      if (!validDay(calendar.month, calendar.day)) problems.push(`${label}的日期不存在`)
      break
    case 'date_range':
      if (!validDay(calendar.month, calendar.day_from) || !validDay(calendar.month, calendar.day_to)) problems.push(`${label}的日期不存在`)
      else if ((num(calendar.day_from) ?? 0) > (num(calendar.day_to) ?? 0)) problems.push(`${label}的开始日晚于结束日`)
      break
    case 'nth_weekday':
      checkInt(problems, calendar.month, `${label}的月份`, 1, 12)
      checkInt(problems, calendar.weekday, `${label}的星期`, 1, 7)
      checkInt(problems, calendar.nth, `${label}的第几个`, 1, 5)
      break
    case 'explicit_dates': {
      const dates = strList(calendar.dates)
      if (dates.length < 1 || dates.length > 20) problems.push(`${label}需要 1–20 个日期`)
      for (const item of dates) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(item) || !validDay(Number(item.slice(5, 7)), Number(item.slice(8, 10)))) problems.push(`${label}的日期「${item}」写法不对，例如 2026-08-15`)
      }
      break
    }
    default:
      problems.push(`${label}还没选日期类型`)
  }
  return problems
}

/**
 * 单个结构化字段的问题（中文，可直接显示）。没有问题返回空数组。
 * content 是整步内容：有的规则跨字段（例如天气权重要覆盖所有季节、特殊时期用了相对日期就要起算日）。
 */
export function fieldProblems(step: GenerationStepName, key: string, content: GenerationContent, refs: WorldRefs): Problems {
  const value = content[key]
  const problems: Problems = []
  if (step === 'speaking_style' && key === 'limits') {
    const limits = asRecord(value)
    for (const band of bandsOf(value, refs.voiceV2)) {
      const pair = Array.isArray(limits[band]) ? (limits[band] as unknown[]) : []
      checkInt(problems, pair[0], `${BAND_LABELS[band]}的每条字数`, ...LIMITS.limitChars)
      checkInt(problems, pair[1], `${BAND_LABELS[band]}的最多条数`, ...LIMITS.limitSentences)
    }
  } else if (step === 'tone' && key === 'band_reminders') {
    const v2 = toneIsV2(content, refs.voiceV2)
    const reminders = asRecord(value)
    for (const band of v2 ? VOICE_BANDS_V2 : BANDS) {
      checkText(problems, reminders[band], `${BAND_LABELS[band]}的提醒`, v2 ? LIMITS.bandReminderV2 : LIMITS.bandReminder, { required: true })
    }
  } else if (step === 'tone' && key === 'tone_examples') {
    const v2 = toneIsV2(content, refs.voiceV2)
    const examples = asRecord(value)
    const seen = new Map<string, Band>()
    for (const band of v2 ? VOICE_BANDS_V2 : BANDS) {
      const items = strList(examples[band])
      checkCount(problems, items.length, `${BAND_LABELS[band]}的范例`, v2 ? LIMITS.toneExamplesV2 : LIMITS.toneExamples, '条')
      items.forEach((item, index) => checkText(problems, item, `${BAND_LABELS[band]}第 ${index + 1} 条`, v2 ? LIMITS.toneExampleV2 : LIMITS.toneExample))
      if (!v2) continue
      // 后端 schema_v2：一半以上不带 ! / ~；同一句不能出现在两档
      const plain = items.filter(item => !EXCLAIM.test(item)).length
      if (items.length && plain < Math.ceil(items.length / 2)) problems.push(`${BAND_LABELS[band]}的范例里带「!」「~」的太多，至少一半要不带`)
      for (const item of items) {
        const other = seen.get(item)
        if (other !== undefined) problems.push(`「${item}」同时出现在${BAND_LABELS[other]}和${BAND_LABELS[band]}，每档要写不同的话`)
        else seen.set(item, band)
      }
    }
  } else if (step === 'tone' && key === 'tense') {
    const tense = asRecord(value)
    checkText(problems, tense.reminder, '别扭时的提醒', LIMITS.tenseReminder, { required: true })
    const pair = Array.isArray(tense.limits) ? (tense.limits as unknown[]) : []
    checkInt(problems, pair[0], '别扭时的每条字数', ...LIMITS.limitChars)
    checkInt(problems, pair[1], '别扭时的最多条数', ...LIMITS.limitSentences)
  } else if (step === 'tone' && key === 'avoid_prefer') {
    const rows = asRows(value)
    checkCount(problems, rows.length, '「不要这样说 → 要这样说」', toneIsV2(content, refs.voiceV2) ? LIMITS.avoidPreferV2 : LIMITS.avoidPrefer, '组')
    rows.forEach((row, index) => {
      checkText(problems, row.avoid, `第 ${index + 1} 组的「不要这样说」`, LIMITS.avoidPreferText, { required: true })
      checkText(problems, row.prefer, `第 ${index + 1} 组的「要这样说」`, LIMITS.avoidPreferText, { required: true })
    })
  } else if (step === 'places' && key === 'places') {
    const rows = asRows(value)
    checkCount(problems, rows.length, '地点', LIMITS.places, '个')
    rows.forEach((row, index) => {
      checkText(problems, row.name, `第 ${index + 1} 个地点的名称`, LIMITS.placeName, { required: true })
      checkText(problems, row.description, `第 ${index + 1} 个地点的描述`, LIMITS.placeDescription)
      checkLines(problems, row.tags, `第 ${index + 1} 个地点的标签`, LIMITS.placeTags, LIMITS.tag)
      if (!PLACE_KINDS.includes(row.kind as never)) problems.push(`第 ${index + 1} 个地点还没选类型`)
    })
    checkUnique(problems, rows.map(row => str(row.name)), '地点名称')
  } else if (step === 'places' && key === 'seasons') {
    const rows = asRows(value)
    checkCount(problems, rows.length, '季节', LIMITS.seasons, '个')
    const months: number[] = []
    rows.forEach((row, index) => {
      checkText(problems, row.name, `第 ${index + 1} 个季节的名称`, LIMITS.seasonName, { required: true })
      checkText(problems, row.note, `第 ${index + 1} 个季节的备注`, LIMITS.seasonNote)
      const own = Array.isArray(row.months) ? row.months.filter((m): m is number => typeof m === 'number') : []
      if (!own.length) problems.push(`第 ${index + 1} 个季节还没选月份`)
      months.push(...own)
      if (row.warmth !== undefined) checkRange(problems, row.warmth, `第 ${index + 1} 个季节的冷暖`, 0, 1)
    })
    checkUnique(problems, rows.map(row => str(row.name)), '季节名称')
    const missing = Array.from({ length: 12 }, (_, i) => i + 1).filter(month => !months.includes(month))
    const repeated = [...new Set(months.filter((month, index) => months.indexOf(month) !== index))]
    if (missing.length) problems.push(`这些月份还没归到任何季节：${missing.join('、')} 月`)
    if (repeated.length) problems.push(`这些月份同时属于两个季节：${repeated.join('、')} 月`)
  } else if (step === 'places' && key === 'weather') {
    const weather = asRecord(value)
    const kinds = strList(weather.kinds)
    if (!kinds.length) problems.push('至少选一种天气')
    const weights = asRecord(weather.seasonal_weights)
    for (const season of refs.seasons) {
      const table = asRecord(weights[season])
      const total = Object.entries(table).filter(([kind]) => kinds.includes(kind)).reduce((sum, [, n]) => sum + (num(n) ?? 0), 0)
      if (total <= 0) problems.push(`「${season}」的天气比例全是 0，至少给一种天气填大于 0 的数`)
    }
    const stale = Object.keys(weights).filter(season => !refs.seasons.includes(season))
    if (stale.length) problems.push(`天气比例里有已经不存在的季节：${stale.join('、')}`)
    for (const [kind, items] of Object.entries(asRecord(weather.blocks))) {
      if (!kinds.includes(kind)) problems.push('「不宜做的事」里有没选中的天气')
      checkLines(problems, items, `${kind} 天不宜做的事`, LIMITS.weatherBlocks, LIMITS.weatherBlock)
    }
  } else if (step === 'places' && key === 'geography') {
    checkText(problems, asRecord(value).description, '地理', LIMITS.geography)
  } else if (step === 'places' && key === 'physics') {
    const rows = asRows(value)
    if (rows.length > LIMITS.physics) problems.push(`物理约束最多 ${LIMITS.physics} 条，现在 ${rows.length} 条`)
    rows.forEach((row, index) => {
      checkText(problems, row.fact, `第 ${index + 1} 条物理约束`, LIMITS.physicsFact, { required: true })
      checkRefs(problems, row.seasons, refs.seasons, `第 ${index + 1} 条物理约束的季节`)
      checkLines(problems, row.forbid, `第 ${index + 1} 条物理约束的禁用词`, LIMITS.physicsForbid, LIMITS.physicsForbidText)
    })
  } else if (step === 'rhythm' && key === 'activities') {
    problems.push(...activitiesProblems(value, '活动', LIMITS.activities, refs))
  } else if (step === 'festivals' && key === 'festivals') {
    const rows = asRows(value)
    if (rows.length > LIMITS.festivals) problems.push(`节日最多 ${LIMITS.festivals} 个`)
    rows.forEach((row, index) => {
      const label = `第 ${index + 1} 个节日`
      checkText(problems, row.name, `${label}的名称`, LIMITS.festivalName, { required: true })
      checkText(problems, row.note, `${label}的备注`, LIMITS.festivalNote)
      problems.push(...calendarProblems(row.calendar, label))
      for (const [part, n] of Object.entries(asRecord(row.window))) checkInt(problems, n, `${label}的前后天数（${part}）`, ...LIMITS.window)
      problems.push(...activitiesProblems(row.inject, `${label}的活动`, LIMITS.inject, refs))
    })
    checkUnique(problems, rows.map(row => str(row.name)), '节日名称')
  } else if (step === 'festivals' && key === 'special_periods') {
    const rows = asRows(value)
    if (rows.length > LIMITS.periods) problems.push(`特殊时期最多 ${LIMITS.periods} 个`)
    rows.forEach((row, index) => {
      const label = `第 ${index + 1} 个特殊时期`
      checkText(problems, row.name, `${label}的名称`, LIMITS.periodName, { required: true })
      if (!DAY_KINDS.includes(row.day_kind as never)) problems.push(`${label}还没选日子类型`)
      if (row.offset !== undefined) {
        const [low, high] = Array.isArray(row.offset) ? row.offset : []
        checkInt(problems, low, `${label}的开始偏移`, ...LIMITS.offset)
        checkInt(problems, high, `${label}的结束偏移`, ...LIMITS.offset)
        if ((num(low) ?? 0) > (num(high) ?? 0)) problems.push(`${label}的开始偏移大于结束偏移`)
      } else {
        const calendar = asRecord(row.calendar)
        const start = asRecord(calendar.start)
        const end = asRecord(calendar.end)
        // D12：开始晚于结束表示跨年（寒假 12/20–2/15），写成一段，不报错
        if (!validDay(start.month, start.day) || !validDay(end.month, end.day)) problems.push(`${label}的日期不存在`)
      }
      problems.push(...activitiesProblems(row.activities, `${label}的活动`, LIMITS.periodActivities, refs))
    })
    checkUnique(problems, rows.map(row => str(row.name)), '特殊时期名称')
  } else if (step === 'festivals' && key === 'anchor') {
    const needs = asRows(content.special_periods).some(row => row.offset !== undefined)
    const anchor = value === undefined || value === null ? null : asRecord(value)
    if (needs && !anchor) problems.push('有特殊时期按「起算日前后」计算，需要填起算日')
    if (anchor && !validDay(anchor.month, anchor.day)) problems.push('起算日的日期不存在')
    if (anchor && !needs) problems.push('没有特殊时期按起算日计算，起算日要清空')
  }
  return problems
}

/** 整步的前端校验：key → 第一屏要显示的问题（多条用分号连起来） */
export function contentProblems(step: GenerationStepName, keys: string[], content: GenerationContent, refs: WorldRefs): Record<string, string> {
  const result: Record<string, string> = {}
  for (const key of keys) {
    const problems = fieldProblems(step, key, content, refs)
    if (problems.length) result[key] = problems.slice(0, 3).join('；') + (problems.length > 3 ? `；还有 ${problems.length - 3} 处` : '')
  }
  return result
}

/**
 * 第 6 步改季节名时，天气比例按位置跟着改名，免得权重表挂在旧名字上。
 * prev / next 是改动前后的季节行；返回新的 weather（没有变化时原样返回）。
 */
export function renameSeasonWeights(weather: unknown, prev: unknown, next: unknown): unknown {
  const before = asRows(prev).map(row => str(row.name).trim())
  const after = asRows(next).map(row => str(row.name).trim())
  const record = asRecord(weather)
  const weights = asRecord(record.seasonal_weights)
  if (!Object.keys(weights).length) return weather
  const renamed: Record<string, unknown> = {}
  for (const [season, table] of Object.entries(weights)) {
    const index = before.indexOf(season)
    const name = index >= 0 && before.length === after.length ? after[index] : season
    if (name) renamed[name] = table
  }
  return { ...record, seasonal_weights: renamed }
}

/** D12：特殊时期 calendar 的开始晚于结束，即跨年（当年开始到年底，再从年初到结束） */
export function isCrossYear(calendar: unknown): boolean {
  const { start, end } = asRecord(calendar)
  const from = asRecord(start)
  const to = asRecord(end)
  const [sm, sd, em, ed] = [num(from.month), num(from.day), num(to.month), num(to.day)]
  if (sm === null || sd === null || em === null || ed === null) return false
  return sm * 100 + sd > em * 100 + ed
}
