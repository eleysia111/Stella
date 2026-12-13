/**
 * 伴侣自身状态 API 服务
 * 契约定义：docs/COMPANION-STATUS-CONTRACT.md
 */

import { apiClient } from './client'
import { Envelope, StatusEnvelope, unwrap, unwrapStatus } from './response'

/**
 * 伴侣羁绊等级与好感度
 */
export interface CompanionBonding {
  role_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  entity_type: 'companion'
  affection_level: number // 0-5
  affection_value: number // 0-100
  bond_tier: 'stranger' | 'acquaintance' | 'companion' | 'soulmate' | 'intimate'
  bond_progress: number // 0-100
  bond_stage_name: string
  updated_at: string // ISO 8601
  metadata: {
    source: string
    observation_window_days: number
  }
}

/**
 * 角色自身心境（GET /v1/roles/{role_id}/companion-mood，D24 §7.3）
 *
 * 来自 Core 的 mood_role_daily：角色全局、按逻辑日，不属于任何联系人或 scope。
 * 当日已有记录时 source=persisted，否则为与写入共用公式的只读投影 source=projected。
 *
 * drivers 只是「今天已经发生、对心情有影响的活动」，不是心情的完整成因——
 * 回复、前一天的延续、日期扰动同样参与计算。日程已展示这些活动，心境区不再复放。
 *
 * expression 是 Core 后台按当日成熟事件生成的第一人称心境表达（source=llm），
 * 只在 expression_status=ready 时非空。它是模型生成的主观感受，不是经历陈述。
 */
export type MoodBand = 'positive' | 'neutral' | 'low'

export interface MoodDriver {
  entry_id: string
  /** 活动事实陈述，原样显示 */
  material: string
  delta: number
}

export interface CompanionMood {
  role_id: string
  day_key: string
  mood: number
  band: MoodBand
  components: Record<string, number>
  source: 'persisted' | 'projected'
  drivers: MoodDriver[]
  expression_status: MoodExpressionStatus
  expression: MoodExpression | null
}

export type MoodExpressionStatus = 'not_generated' | 'insufficient_evidence' | 'pending' | 'ready' | 'failed'

export interface MoodExpression {
  text: string
  source: 'llm'
  /** ISO-8601 UTC */
  generated_at: string
  source_event_ids: string[]
}

/**
 * 可展示的心境表达；非 ready 或对象不完整一律返回 null。
 * 非 ready 状态界面只留 band，不补占位独白，也不当成请求失败。
 */
export function readyMoodExpression(mood: Pick<CompanionMood, 'expression_status' | 'expression'> | null | undefined): MoodExpression | null {
  if (!mood || mood.expression_status !== 'ready') return null
  const expression = mood.expression
  if (!expression || typeof expression !== 'object') return null
  if (expression.source !== 'llm') return null
  if (typeof expression.text !== 'string' || !expression.text.trim()) return null
  if (typeof expression.generated_at !== 'string' || !expression.generated_at) return null
  if (!Array.isArray(expression.source_event_ids)) return null
  return expression
}

const MOOD_BAND_LABELS: Record<MoodBand, string> = {
  positive: '心情不错',
  neutral: '心情平静',
  low: '有点低落'
}

/** 未知档位原样显示，不猜测 */
export const moodBandLabel = (band: string) => MOOD_BAND_LABELS[band as MoodBand] ?? band

class CompanionService {
  /**
   * 获取伴侣自身羁绊等级与好感度
   */
  async getBonding(
    roleId: string,
    signal?: AbortSignal
  ): Promise<CompanionBonding> {
    const response = await apiClient.get<StatusEnvelope<CompanionBonding>>(
      `/v1/roles/${encodeURIComponent(roleId)}/companion-bonding`,
      { signal }
    )
    return unwrapStatus(response)
  }

  /**
   * 角色自身心境。使用生产 API 统一包络 {success,data,error,meta}，
   * 与 companion-bonding 的 fixture 专属 StatusEnvelope 不同。
   */
  async getMood(roleId: string, signal?: AbortSignal): Promise<CompanionMood> {
    if (!roleId) throw new Error('role_id is required for companion mood')
    return unwrap(await apiClient.get<Envelope<CompanionMood>>(
      `/v1/roles/${encodeURIComponent(roleId)}/companion-mood`,
      { signal }
    ))
  }
}

export const companionService = new CompanionService()
