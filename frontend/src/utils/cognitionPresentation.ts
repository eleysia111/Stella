/**
 * G31（A2）：认知页的信念与联系人事实写成自然中文，不露英文键名、JSON 和机器 ID。
 *
 * 信念字典由 Core `update_belief` 写入：stance / confidence / evidence_ids / formed_at / provenance。
 * provenance 里是 schema、candidate_fingerprint、source_event_id（`turn:…`），都不上卡片。
 * 其余将来新增的键：只显示值，键名是英文就不显示。
 */
import { projectDateParts } from '@/utils/time'

/** 卡片上不显示的键：正文、元数据另行呈现，机器字段直接隐藏 */
const HIDDEN_KEYS = new Set([
  'stance', 'confidence', 'evidence_ids', 'formed_at',
  'provenance', 'schema', 'candidate_fingerprint', 'source_event_id', 'fingerprint'
])

const ASCII_KEY = /^[\x20-\x7e]+$/
const pad = (value: number) => String(value).padStart(2, '0')

/** 「12/03 17:32」，Asia/Shanghai；解析不了返回 null */
export function shortProjectDateTime(value: unknown): string | null {
  if (typeof value !== 'string' || !value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  const { month, day, hour, minute } = projectDateParts(date)
  return `${pad(month)}/${pad(day)} ${pad(hour)}:${pad(minute)}`
}

/**
 * 任意值 → 一句自然的话：列表用顿号连，对象只取值（中文键写成「键：值」），不出现花括号。
 * 空值返回空串，调用方自己决定占位。
 */
export function naturalValueText(value: unknown, depth = 0): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : ''
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (depth > 3) return ''
  if (Array.isArray(value)) {
    return value.map(item => naturalValueText(item, depth + 1)).filter(Boolean).join('、')
  }
  if (typeof value === 'object') {
    return Object.entries(value as Record<string, unknown>)
      .filter(([key]) => !HIDDEN_KEYS.has(key))
      .map(([key, item]) => {
        const text = naturalValueText(item, depth + 1)
        if (!text) return ''
        return ASCII_KEY.test(key) ? text : `${key}：${text}`
      })
      .filter(Boolean)
      .join('，')
  }
  return ''
}

export interface BeliefSideView {
  stance: string | null
  confidence: number | null
  evidenceCount: number
  /** 「形成于 12/03 17:32」，没有 formed_at 时为 null */
  formedLabel: string | null
  /** 其余字段，只有值，没有英文键名 */
  extras: string[]
}

export function beliefSide(value: Record<string, unknown> | null | undefined): BeliefSideView {
  if (!value || typeof value !== 'object') {
    return { stance: null, confidence: null, evidenceCount: 0, formedLabel: null, extras: [] }
  }
  const stance = typeof value.stance === 'string' && value.stance.trim() ? value.stance.trim() : null
  const confidence = typeof value.confidence === 'number' && Number.isFinite(value.confidence) ? value.confidence : null
  const evidenceCount = Array.isArray(value.evidence_ids) ? value.evidence_ids.length : 0
  const formed = shortProjectDateTime(value.formed_at)
  const extras = Object.entries(value)
    .filter(([key]) => !HIDDEN_KEYS.has(key))
    .map(([key, item]) => {
      const text = naturalValueText(item)
      if (!text) return ''
      return ASCII_KEY.test(key) ? text : `${key}：${text}`
    })
    .filter(Boolean)
  return { stance, confidence, evidenceCount, formedLabel: formed ? `形成于 ${formed}` : null, extras }
}

const PREVIOUS_PREFIX = /^\s*previous\s+stance\s*[:：]\s*/i

/**
 * Core K45（`d15f554`）起 history_summary 只存之前那句看法；之前写进库里的旧记录仍是
 * 「previous stance: <旧看法>」，所以照样去掉这个英文前缀。和「最初」那段一样就不再显示，免得同一句话出现两次。
 */
export function beliefHistoryText(summary: string | null | undefined, previousStance: string | null): string | null {
  if (typeof summary !== 'string') return null
  const text = summary.replace(PREVIOUS_PREFIX, '').trim()
  if (!text) return null
  if (previousStance && text === previousStance.trim()) return null
  return text
}
