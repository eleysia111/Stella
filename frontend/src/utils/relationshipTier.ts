import { DEFAULT_MIN_TIER, RELATIONSHIP_TIERS, type RelationshipTier, type TierPolicy } from '@/api/wechatChannel'

/** D16 / D18：五个关系等级的中文名，滑块刻度和主页「主动消息」共用 */
export const TIER_LABELS: Record<RelationshipTier, string> = {
  stranger: '陌生',
  acquaintance: '熟人',
  close: '亲近',
  romantic_interest: '心动',
  confirmed_romance: '恋人'
}

export function tierLabel(tier: string | null | undefined): string {
  return (tier && TIER_LABELS[tier as RelationshipTier]) || tier || '未知'
}

export function isRelationshipTier(value: unknown): value is RelationshipTier {
  return typeof value === 'string' && (RELATIONSHIP_TIERS as readonly string[]).includes(value)
}

/** 滑块用下标；后端给了不认识的值时按默认档（D16：缺省视为 close） */
export function tierIndex(tier: string | null | undefined): number {
  const index = RELATIONSHIP_TIERS.indexOf((isRelationshipTier(tier) ? tier : DEFAULT_MIN_TIER) as RelationshipTier)
  return index
}

export function tierAt(index: number): RelationshipTier {
  return RELATIONSHIP_TIERS[Math.min(Math.max(Math.round(index), 0), RELATIONSHIP_TIERS.length - 1)]
}

/** 整点的时长写成「2 小时」「1 天」，不带「0 分钟」 */
export function compactDuration(seconds: number): string {
  if (seconds >= 86400 && seconds % 86400 === 0) return `${seconds / 86400} 天`
  if (seconds >= 3600 && seconds % 3600 === 0) return `${seconds / 3600} 小时`
  if (seconds >= 3600) return `${Math.floor(seconds / 3600)} 小时 ${Math.round((seconds % 3600) / 60)} 分钟`
  return `${Math.max(1, Math.round(seconds / 60))} 分钟`
}

/**
 * 当前档位的效果说明。数值来自后端的档位策略（relationship_tier_policies，K20），前端不写死；没给时只说档位名。
 * 例：「亲近：伴侣每天最多主动找你 3 次，你不说话 2 小时后才会找你」
 */
export function describeTier(tier: RelationshipTier, policy?: TierPolicy | null): string {
  const name = TIER_LABELS[tier]
  if (!policy || !Number.isFinite(policy.nominal_quota) || !Number.isFinite(policy.min_silence_seconds)) return name
  const silence = compactDuration(policy.min_silence_seconds)
  if (policy.nominal_quota <= 0) {
    const cap = Number.isFinite(policy.hard_cap) && policy.hard_cap > 0 ? `（每天最多 ${policy.hard_cap} 次）` : ''
    return `${name}：伴侣一般不主动找你，只有特别想分享的事才会破例${cap}，而且你不说话 ${silence}后才会`
  }
  return `${name}：伴侣每天最多主动找你 ${policy.nominal_quota} 次，你不说话 ${silence}后才会找你`
}
