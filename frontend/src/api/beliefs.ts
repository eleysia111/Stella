/**
 * B2 信念只读 API
 *
 * 契约：docs/B2-COGNITION-READ-CONTRACT.md
 *   GET /api/v1/beliefs?role_id={role}&page=1&pageSize=20（D24：不再传 scope_id）
 *   data={items,total,page,pageSize,role_id,scope_id}
 *
 * 每个 item 只包含 observer_role_id / subject_entity_id / current / previous /
 * history_summary / updated_at。current 与 previous 是世界观字典，不是字符串。
 */

import { apiClient } from './client'
import { Envelope, unwrap } from './response'
import type { ContactIdentity } from './contacts'

/** 信念条目：字段严格对齐后端 BeliefState 的只读投影 */
export interface Belief {
  observer_role_id: string
  subject_entity_id: string
  /** D25 §3.4：subject_entity_id 的身份块；K38 之前的后端没有 */
  subject?: ContactIdentity
  /** 世界观/认知字典，结构由后端定义，前端只做键值渲染 */
  current: Record<string, unknown>
  previous: Record<string, unknown> | null
  history_summary: string
  updated_at: string
}

export interface BeliefsPage {
  items: Belief[]
  total: number
  page: number
  pageSize: number
  role_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
}

export interface BeliefsParams {
  roleId: string
  page?: number
  pageSize?: number
}

export async function getBeliefs(params: BeliefsParams, signal?: AbortSignal): Promise<BeliefsPage> {
  const { roleId, page = 1, pageSize = 20 } = params
  return unwrap(
    await apiClient.get<Envelope<BeliefsPage>>('/v1/beliefs', {
      params: {
        role_id: roleId,
        page,
        pageSize
      },
      signal
    })
  )
}

/** 把 current/previous 字典转成可读的键值列表；非字符串值用紧凑 JSON 展示 */
export function beliefEntries(value: Record<string, unknown> | null | undefined): { key: string; text: string }[] {
  if (!value || typeof value !== 'object') return []
  return Object.entries(value).map(([key, raw]) => ({
    key,
    text: typeof raw === 'string' ? raw : JSON.stringify(raw)
  }))
}

/** 信念字典里作为正文展示、或作为审计元数据单独呈现的键 */
const STANCE_KEY = 'stance'
const META_KEYS = new Set(['confidence', 'evidence_ids'])

/**
 * 拆出信念的正文（stance）与其余字段。
 *
 * 后端 current/previous 是自由结构字典，目前写入方都用 stance 放角色的话；
 * 把它当正文渲染，confidence / evidence_ids 作为元数据，其余未知键仍按键值列出——
 * 结构变化时不丢信息，只是回退成字段表。stance 不是字符串时同样回退。
 */
export function beliefStance(value: Record<string, unknown> | null | undefined): {
  stance: string | null
  confidence: number | null
  evidenceCount: number
  rest: { key: string; text: string }[]
} {
  if (!value || typeof value !== 'object') return { stance: null, confidence: null, evidenceCount: 0, rest: [] }
  const raw = value[STANCE_KEY]
  const stance = typeof raw === 'string' && raw.trim() ? raw : null
  const confidence = typeof value.confidence === 'number' && Number.isFinite(value.confidence) ? value.confidence : null
  const evidenceCount = Array.isArray(value.evidence_ids) ? value.evidence_ids.length : 0
  const rest = beliefEntries(value).filter(entry =>
    !META_KEYS.has(entry.key) && !(entry.key === STANCE_KEY && stance !== null)
  )
  return { stance, confidence, evidenceCount, rest }
}
