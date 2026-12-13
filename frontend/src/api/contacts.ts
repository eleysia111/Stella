/**
 * 联系人 API 服务
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, Page, isCanceled, listResult, requestFailure, unwrap } from './response'

/** 与后端 app/schemas.py 的 ContactCreate / ContactPatch 严格对应；时间戳由后端生成。 */
export interface Contact {
  entity_id?: string
  id: string
  name: string
  email?: string
  phone?: string
  tags?: string[]
  description?: string
  relatedRoles?: string[]
  createdAt: string
  updatedAt: string
  scope_id?: string
  /** 后端 profile 字段，只读；未注入 Core 时为 null */
  profile?: Record<string, any> | null
  management_only?: boolean
  /** D25 §3.2：通讯录条目也带身份块；`name` 改了，下次读取 `display_name` 随之改变 */
  display_name?: string
  display_name_source?: DisplayNameSource
  kind?: 'person' | 'group'
  avatar?: ContactAvatarRef | null
}

/**
 * 显示名从哪一级来（D25 §2.1，优先级从高到低）。
 * `masked_id` 是最后一级：`微信用户 ··ab12` / `群聊 ··ab12`，界面用普通字体显示，不再用等宽字。
 */
export type DisplayNameSource =
  | 'address_book'
  | 'channel_remark'
  | 'channel_nickname'
  | 'channel_group_nickname'
  | 'masked_id'

/** 联系人头像引用（D25 §3），形状同角色素材；`url` 带 `/api` 前缀，要经 fetchApiBlob 取 */
export interface ContactAvatarRef {
  url: string
  updated_at: string | null
}

/**
 * 联系人身份块（D25 §3）：关系列表、通讯录、关系详情、记忆的 `entities`、信念的 `subject` 都是这一组字段。
 * `entity_id` 原值只放在悬停提示和折叠区，不当名字显示。
 */
export interface ContactIdentity {
  entity_id: string
  display_name: string
  display_name_source: DisplayNameSource
  kind: 'person' | 'group'
  avatar: ContactAvatarRef | null
}

/** 人的「出现过的群」（D25 §3.3）；`entity_id` 只用来跳到群条目，不显示 */
export interface ContactGroupRef {
  entity_id: string
  display_name: string
  display_name_source: DisplayNameSource
  last_seen_at: string | null
}

const NAME_SOURCES: readonly DisplayNameSource[] = [
  'address_book', 'channel_remark', 'channel_nickname', 'channel_group_nickname', 'masked_id'
]

/** 群的 entity_id 是 `…@chatroom`；名录里查不到某个 ID 时只能靠它判断是不是群 */
export function looksLikeGroup(entityId: string): boolean {
  return entityId.endsWith('@chatroom')
}

/**
 * D25 §2.1 第 4 级的写法：ID 末 4 位，与渠道白名单的「会话 ··ab12」同一种。
 * 只给名录里没有的 ID 用（例如联系人列表还没读完时），后端给了 display_name 就以后端为准。
 */
export function maskedContactName(entityId: string, kind?: 'person' | 'group'): string {
  const isGroup = (kind ?? (looksLikeGroup(entityId) ? 'group' : 'person')) === 'group'
  const core = entityId.replace(/@chatroom$/, '')
  return `${isGroup ? '群聊' : '微信用户'} ··${core.slice(-4)}`
}

function avatarOf(value: unknown): ContactAvatarRef | null {
  const avatar = value as Record<string, unknown> | null | undefined
  return avatar && typeof avatar.url === 'string' && avatar.url
    ? { url: avatar.url, updated_at: typeof avatar.updated_at === 'string' ? avatar.updated_at : null }
    : null
}

/**
 * 读出一行的身份块。契约保证 `display_name` 永远非空；缺了、或者名字就是 ID 本身，
 * 都按第 4 级的写法显示脱敏 ID，不把 `wxid_…` 当名字（验收：全站没有 wxid 作为主名字）。
 */
export function contactIdentityOf(raw: Record<string, unknown> | null | undefined): ContactIdentity | null {
  const entityId = typeof raw?.entity_id === 'string' ? raw.entity_id : ''
  if (!raw || !entityId) return null
  const kind: 'person' | 'group' = raw.kind === 'group' || raw.kind === 'person'
    ? raw.kind
    : looksLikeGroup(entityId) ? 'group' : 'person'
  const name = typeof raw.display_name === 'string' ? raw.display_name.trim() : ''
  const avatar = avatarOf(raw.avatar)
  if (!name || name === entityId) {
    return { entity_id: entityId, display_name: maskedContactName(entityId, kind), display_name_source: 'masked_id', kind, avatar }
  }
  const source = NAME_SOURCES.includes(raw.display_name_source as DisplayNameSource)
    ? raw.display_name_source as DisplayNameSource
    : 'channel_nickname'
  return { entity_id: entityId, display_name: name, display_name_source: source, kind, avatar }
}

/** 「出现过的群」：只收形状完整的项，保持后端给的顺序（最近说话在前） */
export function contactGroupsOf(value: unknown): ContactGroupRef[] {
  if (!Array.isArray(value)) return []
  return value.flatMap(item => {
    const row = (item ?? {}) as Record<string, unknown>
    const identity = contactIdentityOf({ ...row, kind: 'group' })
    if (!identity) return []
    return [{
      entity_id: identity.entity_id,
      display_name: identity.display_name,
      display_name_source: identity.display_name_source,
      last_seen_at: typeof row.last_seen_at === 'string' ? row.last_seen_at : null
    }]
  })
}

/**
 * 私聊的收尾记录（D26 §8）。`linger`：她简短收了个尾；`closed`：这段聊天已经收尾，她没有再回。
 * `summary` 由 Core 按固定模板写好（「昨晚 23:40 双方道了晚安」），前端原样显示。
 */
export interface ConversationClosure {
  state: 'linger' | 'closed'
  reason: string
  summary: string
  decided_at: string
  proactive_hold_until: string | null
}

/** 只收形状完整的收尾记录；没有或认不出时为 null（当作没有收尾） */
export function conversationClosureOf(value: unknown): ConversationClosure | null {
  const raw = value as Record<string, unknown> | null | undefined
  if (!raw || typeof raw !== 'object') return null
  if (raw.state !== 'linger' && raw.state !== 'closed') return null
  if (typeof raw.summary !== 'string' || !raw.summary.trim() || typeof raw.decided_at !== 'string') return null
  return {
    state: raw.state,
    reason: typeof raw.reason === 'string' ? raw.reason : '',
    summary: raw.summary.trim(),
    decided_at: raw.decided_at,
    proactive_hold_until: typeof raw.proactive_hold_until === 'string' ? raw.proactive_hold_until : null
  }
}

/** 关系状态（只读，字段名对齐后端 /contacts/{entity_id}/relationship） */
export interface RelationshipState {
  entity_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  /** D25 §3.3：人「出现过的群」，按最近说话倒序；群自己没有这个字段 */
  groups?: ContactGroupRef[]
  /** D26 §8：私聊最近一次收尾；没有收尾记录时为 null，K39 之前的后端没有这个字段 */
  closure?: ConversationClosure | null
  tier: 'close' | 'familiar' | 'casual' | 'stranger' | 'unknown'
  /** 关系维度：trust, affection, attachment, romantic_attraction, tension */
  dimensions: Record<string, number>
  last_updated?: string
  evidence_count: number
  derived_tier: string
}

/** 关系证据条目（字段名对齐后端 /contacts/{entity_id}/relationship-evidence） */
export interface RelationshipEvidence {
  timestamp: string
  event_type: string
  evidence_summary: string
  source_memory_id?: string
  source_memory_ids: string[]
  source_event_ids: string[]
  impact: { dimension: string; change: number }
  valence: number
  importance: number
}

/**
 * 证据去重键。
 *
 * 契约给的是 `source_memory_ids` / `source_event_ids` 两个数组，单数 `source_memory_id`
 * 可能缺失。只用单数字段作键，会把「同时间、同摘要、但来源数组不同」的两条证据误并成一条。
 * 数组先排序再拼，避免后端返回顺序不同导致同一条被当成两条。
 *
 * 残留限制：两条证据在来源标识上完全为空时，仍只能按时间 + 摘要判定，无法区分。
 */
export function evidenceDedupeKey(item: RelationshipEvidence): string {
  const sources = [
    ...(item.source_memory_ids ?? []).map((id) => `m:${id}`),
    ...(item.source_event_ids ?? []).map((id) => `e:${id}`)
  ].sort().join(',')
  return `${item.timestamp}|${sources || item.source_memory_id || ''}|${item.evidence_summary}`
}

/** 情绪状态（只读，字段名对齐后端 /contacts/{entity_id}/emotion） */
export interface EmotionState {
  entity_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  /** 当前情绪维度：joy, sadness, fear, anger, trust, anticipation, arousal */
  current_emotion: Record<string, number>
  /** 情绪趋势：improving, declining, stable */
  emotion_trend: 'improving' | 'declining' | 'stable'
  last_updated?: string
}

/**
 * 知识事实（只读，字段名对齐 B2 契约 docs/B2-COGNITION-READ-CONTRACT.md）。
 *
 * 后端已按规范化 (subject,predicate,object) 语义去重，返回的是代表行加聚合字段：
 * fact_ids / memory_ids / duplicate_count。前端不再按 fact_id 二次去重。
 */
export interface Fact {
  /** 代表行 id */
  fact_id: string
  subject: string
  predicate: string
  /** 可能是字符串或结构化对象，渲染时按需 JSON 化 */
  object: unknown
  confidence: number
  valid_from: string
  /** 同一语义下的全部 fact 主键 */
  fact_ids: string[]
  /** 全部来源记忆 id */
  memory_ids: string[]
  /** 合并的同义记录数 */
  duplicate_count: number
}

export interface FactsPage {
  items: Fact[]
  total: number
  page: number
  pageSize: number
  role_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  entity_id: string
}

/**
 * 角色对联系人的第一人称印象（LLM 按人格生成，后端缓存）。
 *
 * impression 为 null 时 reason 说明原因：
 * - not_generated：有事实但还没生成过，可由用户显式触发 refresh
 * - insufficient_facts：没有可见事实，不允许生成（防止无依据创作）
 *
 * source_fact_ids 是实际喂给模型的事实 id，用于把印象回溯到具体事实。
 */
export interface ContactImpression {
  entity_id: string
  role_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  impression: string | null
  generated_at: string | null
  model: string | null
  source_fact_ids: string[]
  max_valid_from: string | null
  /** 生成之后来源事实集合有增删或失效 */
  stale: boolean
  reason?: 'not_generated' | 'insufficient_facts'
}

export interface ContactsListParams {
  role_id?: string
  page?: number
  pageSize?: number
  search?: string
}
export interface RelationshipEvidencePage {
  evidence: RelationshipEvidence[]
  total: number
  offset: number
  count: number
}

class ContactsService {
  private roleId: string | null = null

  /** D24：上下文只有角色；scope 由后端固定为 wechatauto，前端不传 */
  setRoleContext(context: { role_id: string } | null) {
    this.roleId = context?.role_id ?? null
  }


  async getContactsList(params?: ContactsListParams, signal?: AbortSignal) {
    const role_id = params?.role_id ?? this.roleId
    if (!role_id) throw new Error('role_id is required for contacts list')
    return listResult(await apiClient.get<Envelope<Page<Contact>>>(API_ENDPOINTS.contactsList, {
      params: { ...params, role_id }, signal
    }))
  }

  async getContactDetail(id: string, roleId?: string, signal?: AbortSignal) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for contact detail')
    return unwrap(await apiClient.get<Envelope<Contact>>(API_ENDPOINTS.contactsDetail(encodeURIComponent(id)), {
      params: { role_id }, signal
    }))
  }

  async createContact(contact: Omit<Contact, 'id' | 'createdAt' | 'updatedAt' | 'profile' | 'management_only'>) {
    const { role_id, entity_id, name, tags, description, relatedRoles } = contact as any
    const finalRoleId = role_id ?? this.roleId
    if (!finalRoleId) throw new Error('role_id is required for contact creation')
    return unwrap(await apiClient.post<Envelope<Contact>>(API_ENDPOINTS.contactsCreate, {
      entity_id, name, tags: tags ?? [], description: description ?? '', relatedRoles: relatedRoles ?? []
    }, { params: { role_id: finalRoleId } }))
  }

  async updateContact(id: string, contact: Partial<Contact>) {
    const { role_id, entity_id, name, tags, description, relatedRoles } = contact as any
    const finalRoleId = role_id ?? this.roleId
    if (!finalRoleId) throw new Error('role_id is required for contact update')
    return unwrap(await apiClient.put<Envelope<Contact>>(API_ENDPOINTS.contactsUpdate(encodeURIComponent(id)),
      { entity_id, name, tags, description, relatedRoles },
      { params: { role_id: finalRoleId } }))
  }

  async deleteContact(id: string, roleId?: string) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for contact deletion')
    return unwrap(await apiClient.delete<Envelope<{ deleted: boolean }>>(API_ENDPOINTS.contactsDelete(encodeURIComponent(id)), {
      params: { role_id }
    }))
  }

  async getRelationshipList(roleId?: string, offset = 0, signal?: AbortSignal) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for relationship list')
    return unwrap(await apiClient.get<Envelope<{ contacts: Record<string, unknown>[]; total: number; offset: number; count: number }>>(API_ENDPOINTS.contactsRelationshipList, {
      params: { role_id, limit: 500, offset }, signal
    }))
  }

  async getRelationship(entityId: string, roleId?: string, signal?: AbortSignal) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for relationship')
    return unwrap(await apiClient.get<Envelope<RelationshipState>>(API_ENDPOINTS.contactsRelationship(encodeURIComponent(entityId)), {
      params: { role_id }, signal
    }))
  }

  /**
   * 关系证据。
   *
   * 后端对「该联系人尚无任何关系证据」返回 404 而不是空集合，但这在产品上是
   * 正常空态，不是故障：联系人刚建立、还没攒够互动时本来就没有证据。
   * 这里把 404 归一成空页，调用方按空态渲染，不再在详情里弹红字。
   * 其余错误（401/403/422…）原样抛出，不吞。
   */
  async getRelationshipEvidence(entityId: string, roleId?: string, offset = 0, signal?: AbortSignal) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for relationship evidence')
    try {
      return unwrap(await apiClient.get<Envelope<RelationshipEvidencePage>>(API_ENDPOINTS.contactsRelationshipEvidence(encodeURIComponent(entityId)), {
        params: { role_id, limit: 500, offset }, signal
      }))
    } catch (failure) {
      if (isCanceled(failure)) throw failure
      const { status, code } = requestFailure(failure)
      if (status === 404 && code === 'NOT_FOUND') {
        return { evidence: [], total: 0, offset, count: 0 } as RelationshipEvidencePage
      }
      throw failure
    }
  }

  async getEmotion(entityId: string, roleId?: string, signal?: AbortSignal) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for emotion')
    return unwrap(await apiClient.get<Envelope<EmotionState>>(API_ENDPOINTS.contactsEmotion(encodeURIComponent(entityId)), {
      params: { role_id }, signal
    }))
  }

  async getFacts(
    entityId: string,
    roleId?: string,
    page = 1,
    pageSize = 20,
    signal?: AbortSignal
  ): Promise<FactsPage> {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for facts')
    return unwrap(await apiClient.get<Envelope<FactsPage>>(API_ENDPOINTS.contactsFacts(encodeURIComponent(entityId)), {
      params: { role_id, page, pageSize }, signal
    }))
  }

  /** 读取已缓存的印象。永不触发模型调用，进页面即可放心请求。 */
  async getImpression(entityId: string, roleId?: string, signal?: AbortSignal): Promise<ContactImpression> {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for impression')
    return unwrap(await apiClient.get<Envelope<ContactImpression>>(API_ENDPOINTS.contactsImpression(encodeURIComponent(entityId)), {
      params: { role_id }, signal
    }))
  }

  /**
   * 显式重新生成印象，会产生一次模型调用（延迟与费用），只能由用户操作触发。
   * 模型不可用时后端返回 503 PROVIDER_UNAVAILABLE，没有模板降级。
   */
  async refreshImpression(entityId: string, roleId?: string, signal?: AbortSignal): Promise<ContactImpression> {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for impression refresh')
    return unwrap(await apiClient.post<Envelope<ContactImpression>>(
      API_ENDPOINTS.contactsImpressionRefresh(encodeURIComponent(entityId)),
      undefined,
      { params: { role_id }, signal }
    ))
  }
}

export const contactsService = new ContactsService()
