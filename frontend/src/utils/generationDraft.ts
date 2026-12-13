/**
 * 角色工坊每一步的统一编辑区（v1.1.1 G8）：把内容摊成「一个字段一个文本框」的草稿，再读回结构化内容。
 * 不依赖 Vue，契约测试直接转成 CommonJS 跑。
 *
 * 每步的字段模板取自 B5 §5 与后端 generation_schema 的校验器（必填 + 可选键），
 * 用于「没有采纳过、也没有候选」时让用户直接手写（B5 §81，origin:"user"）。
 * 内容里出现模板之外的键（后端新增字段）也照样给出编辑框，不丢字段。
 *
 * G40（D29）：工坊第 6 版会话（voiceV2）的说话方式是五档，语气多一行「别扭」（tense）；
 * 第 1 版会话和已经写成三档的内容照旧三档，不悄悄改形状。
 */
import type { GenerationContent, GenerationStepName } from '@/api/roleGeneration'

export type DraftFieldKind = 'text' | 'list' | 'json'

export interface DraftField {
  key: string
  kind: DraftFieldKind
}

export type Drafts = Record<string, string>

interface TemplateField extends DraftField {
  empty: unknown
}

const BANDS = ['stranger', 'acquaintance', 'close'] as const
const BANDS_V2 = [...BANDS, 'romantic_interest', 'confirmed_romance'] as const
const perBand = <T>(value: () => T, bands: readonly string[] = BANDS) => Object.fromEntries(bands.map(band => [band, value()]))
const text = (key: string): TemplateField => ({ key, kind: 'text', empty: '' })
const list = (key: string): TemplateField => ({ key, kind: 'list', empty: [] })
const json = (key: string, empty: unknown): TemplateField => ({ key, kind: 'json', empty })

/** 第 9 步「身边的人」由 PeopleEditor 编辑，不在这里 */
export const STEP_TEMPLATES: Partial<Record<GenerationStepName, TemplateField[]>> = {
  appearance: [text('summary'), text('age_range'), text('build'), text('hair'), text('eyes'), text('clothing'), list('features')],
  personality: [list('stated'), list('inferred'), list('cares'), list('boundaries'), list('tendencies'), text('temper')],
  history: [text('background'), list('past'), text('motivation'), list('undetermined')],
  speaking_style: [
    text('sentence_length'), text('tone'), text('punctuation'), list('catchphrases'), list('address'),
    list('forbidden_expressions'), list('blacklist_extra'),
    // 上限必填；默认值与后端 DEFAULT_LIMITS 一致，不算用户写的内容
    json('limits', { stranger: [15, 3], acquaintance: [30, 3], close: [45, 4] })
  ],
  tone: [json('band_reminders', perBand(() => '')), json('tone_examples', perBand(() => [])), json('avoid_prefer', [])],
  // physics 是 [{fact, seasons?, forbid?}] 对象列表（后端 places 校验器），不是一行一条的文字
  places: [json('places', []), json('geography', { description: '' }), json('seasons', []), json('weather', { kinds: [] }), json('physics', [])],
  rhythm: [json('activities', [])],
  // anchor 只在特殊时期用「起算日前后」时需要；空着就不提交这个键
  festivals: [json('festivals', []), json('special_periods', []), json('anchor', null)]
}

/** 第 2 版说话方式的两步；默认值同 D29 §5 的生成参考 */
const VOICE_V2_TEMPLATES: Partial<Record<GenerationStepName, TemplateField[]>> = {
  speaking_style: [
    ...STEP_TEMPLATES.speaking_style!.filter(item => item.key !== 'limits'),
    json('limits', { stranger: [15, 2], acquaintance: [30, 3], close: [45, 4], romantic_interest: [45, 5], confirmed_romance: [45, 4] })
  ],
  tone: [
    json('band_reminders', perBand(() => '', BANDS_V2)), json('tone_examples', perBand(() => [], BANDS_V2)), json('avoid_prefer', []),
    json('tense', { reminder: '', limits: [40, 3] })
  ]
}

function templateOf(step: GenerationStepName, voiceV2: boolean): TemplateField[] {
  return (voiceV2 ? VOICE_V2_TEMPLATES[step] : undefined) ?? STEP_TEMPLATES[step] ?? []
}

/** 已有内容里这一步是三档写法（第 1 版）：模板就退回三档，免得给第 1 版的语气加上别扭一行 */
function writtenAsV1(step: GenerationStepName, contents: (GenerationContent | null | undefined)[]): boolean {
  const key = step === 'speaking_style' ? 'limits' : step === 'tone' ? 'band_reminders' : null
  if (!key) return false
  return contents.some(content => {
    const value = content?.[key]
    if (!value || typeof value !== 'object' || Array.isArray(value)) return false
    const keys = Object.keys(value)
    return keys.length > 0 && !keys.some(band => band === 'romantic_interest' || band === 'confirmed_romance')
  })
}

export function kindOf(value: unknown): DraftFieldKind {
  if (typeof value === 'string') return 'text'
  if (Array.isArray(value) && value.every(item => typeof item === 'string')) return 'list'
  return 'json'
}

/** 模板说是文字/列表、实际值装不进去时退回 JSON，避免改写时丢信息 */
function fits(kind: DraftFieldKind, value: unknown): boolean {
  if (value === undefined) return true
  if (kind === 'text') return typeof value === 'string'
  if (kind === 'list') return Array.isArray(value) && value.every(item => typeof item === 'string')
  return true
}

/** 编辑区的字段：模板在前，内容里多出来的键在后；同一个键出现在多份内容里只取一次 */
export function draftFields(step: GenerationStepName, contents: (GenerationContent | null | undefined)[], voiceV2 = false): DraftField[] {
  const template = templateOf(step, voiceV2 && !writtenAsV1(step, contents))
  const fields: DraftField[] = []
  const seen = new Set<string>()
  for (const item of template) {
    const sample = contents.find(content => content && item.key in content)?.[item.key]
    fields.push({ key: item.key, kind: fits(item.kind, sample) ? item.kind : 'json' })
    seen.add(item.key)
  }
  for (const content of contents) {
    if (!content) continue
    for (const [key, value] of Object.entries(content)) {
      if (seen.has(key)) continue
      seen.add(key)
      fields.push({ key, kind: kindOf(value) })
    }
  }
  return fields
}

function templateEmpty(step: GenerationStepName, field: DraftField, voiceV2 = false): unknown {
  const item = templateOf(step, voiceV2).find(entry => entry.key === field.key) ?? STEP_TEMPLATES[step]?.find(entry => entry.key === field.key)
  if (item && item.kind === field.kind) return item.empty
  return field.kind === 'text' ? '' : field.kind === 'list' ? [] : null
}

export function toDraftText(kind: DraftFieldKind, value: unknown): string {
  if (value === undefined || value === null) return ''
  if (kind === 'text') return String(value)
  if (kind === 'list') return (value as string[]).join('\n')
  return JSON.stringify(value, null, 2)
}

/** 把一份内容摊成草稿；内容里没有的字段用模板的空值 */
export function draftsFrom(step: GenerationStepName, fields: DraftField[], content: GenerationContent | null | undefined, voiceV2 = false): Drafts {
  return Object.fromEntries(fields.map(field => {
    const value = content && field.key in content ? content[field.key] : templateEmpty(step, field, voiceV2 && fieldsAreV2(step, fields))
    return [field.key, toDraftText(field.kind, value)]
  }))
}

export interface ParsedDraft {
  content: GenerationContent | null
  /** key → 中文错误；只有 JSON 字段会写坏 */
  errors: Record<string, string>
}

/** 读回结构化内容。JSON 字段空着时用模板空值，写坏时标错误、整份返回 null */
export function parseDrafts(step: GenerationStepName, fields: DraftField[], drafts: Drafts, voiceV2 = false): ParsedDraft {
  const content: GenerationContent = {}
  const errors: Record<string, string> = {}
  for (const field of fields) {
    const raw = drafts[field.key] ?? ''
    if (field.kind === 'text') content[field.key] = raw.trim()
    else if (field.kind === 'list') content[field.key] = raw.split('\n').map(line => line.trim()).filter(Boolean)
    else if (!raw.trim()) {
      const empty = templateEmpty(step, field, voiceV2 && fieldsAreV2(step, fields))
      if (empty !== null) content[field.key] = structuredCloneSafe(empty)
    } else {
      try {
        content[field.key] = JSON.parse(raw)
      } catch {
        errors[field.key] = '格式不对，检查括号和引号'
      }
    }
  }
  return { content: Object.keys(errors).length ? null : content, errors }
}

function structuredCloneSafe<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

/** 比较用的规范化：文字去首尾空白，列表去空行，JSON 按解析后的值比（解析不了就比原文） */
function normalized(field: DraftField, raw: string): string {
  if (field.kind === 'text') return raw.trim()
  if (field.kind === 'list') return raw.split('\n').map(line => line.trim()).filter(Boolean).join('\n')
  try {
    return JSON.stringify(JSON.parse(raw))
  } catch {
    return raw.trim()
  }
}

/**
 * 宽松读回：每个字段能解析就给值，写坏的 JSON 字段跳过。给表单算引用表（季节、地点）和实时提示用，
 * 不用于提交（提交走 parseDrafts，写坏就拦下）。
 */
export function looseContent(fields: DraftField[], drafts: Drafts): GenerationContent {
  const content: GenerationContent = {}
  for (const field of fields) {
    const raw = drafts[field.key] ?? ''
    if (field.kind === 'text') content[field.key] = raw.trim()
    else if (field.kind === 'list') content[field.key] = raw.split('\n').map(line => line.trim()).filter(Boolean)
    else if (raw.trim()) {
      try {
        content[field.key] = JSON.parse(raw)
      } catch {
        // 写坏的字段在编辑区里单独提示
      }
    }
  }
  return content
}

/** 两份草稿是否等价：用来判断「来自候选且没改过」 */
export function sameDrafts(fields: DraftField[], a: Drafts, b: Drafts): boolean {
  return fields.every(field => normalized(field, a[field.key] ?? '') === normalized(field, b[field.key] ?? ''))
}

/**
 * 语气这一步的字段里有没有 tense：有就是第 2 版。说话方式靠不出来（两版字段一样），按会话版本。
 * 只在 voiceV2 为真时调用，用来避免第 6 版会话里的第 1 版语气拿到五档空值。
 */
function fieldsAreV2(step: GenerationStepName, fields: DraftField[]): boolean {
  return step !== 'tone' || fields.some(field => field.key === 'tense')
}

/** 单个字段是否等于空白（默认上限这类模板预填值也算空白，两版的都算） */
function isFieldEmpty(step: GenerationStepName, field: DraftField, raw: string): boolean {
  const value = normalized(field, raw)
  if (!value || ['[]', '{}', '""', 'null'].includes(value)) return true
  return [false, true].some(voiceV2 => {
    const empty = templateEmpty(step, field, voiceV2)
    return empty !== null && value === JSON.stringify(empty)
  })
}

export interface GenerationDraft {
  /** 要发给「AI 生成」的草稿；编辑区是空的时为 null，不发送 */
  draft: GenerationContent | null
  /** key → 中文错误；只有写坏的 JSON 字段 */
  errors: Record<string, string>
}

/**
 * G13（D11）：「AI 生成」时附带的草稿。只放写了内容的字段（空字段和模板默认值不发，让模型自己补），
 * 编辑区整体为空就不发送。JSON 字段写坏时不猜，返回错误，由调用方提示改好再生成。
 */
export function draftForGeneration(step: GenerationStepName, fields: DraftField[], drafts: Drafts): GenerationDraft {
  const filled = fields.filter(field => !isFieldEmpty(step, field, drafts[field.key] ?? ''))
  if (!filled.length) return { draft: null, errors: {} }
  // 空字段已经去掉，这里不会用到模板空值，版本无所谓
  const parsed = parseDrafts(step, filled, drafts)
  return { draft: parsed.content, errors: parsed.errors }
}

/** 编辑区是否等于空白模板（默认上限这类预填值不算内容）。空着就不能采纳 */
export function isDraftEmpty(step: GenerationStepName, fields: DraftField[], drafts: Drafts): boolean {
  return fields.every(field => isFieldEmpty(step, field, drafts[field.key] ?? ''))
}
