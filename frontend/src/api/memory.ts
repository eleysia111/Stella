/** 记忆管理与 Memory 2.0 只读 API。 */
import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, Page, listResult, unwrap } from './response'
import type { ContactIdentity } from './contacts'

export type MemoryLayer = 'event' | 'episodic' | 'semantic' | 'procedural' | 'core_profile' | 'session' | 'belief'
export type Retention = 'short' | 'mid' | 'long'

/** D24 §7.4：记忆是在哪说的；整理会把几处合成一条，所以是数组（后端已去重）。不含群 ID 和 wxid */
export interface MemoryOrigin {
  conversation_kind: 'private' | 'group'
  /** 「私聊」/ 群名 /「一个群」 */
  label: string
}

export interface Memory {
  id: string
  title: string
  content: string
  tags?: string[]
  createdAt: string
  updatedAt: string
  relatedMemories?: string[]
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  /** D24：来源；K34 之前的后端没有 */
  origins?: MemoryOrigin[]
  provenance?: { source_event_id?: string | null; extracted_by?: string; evidence_ids?: string[] }
  event_occurred_at?: string | null
  ttl_seconds?: number | null
  layer?: MemoryLayer
  importance?: number
  confidence?: number
  lifecycle?: 'candidate' | 'active' | 'consolidated' | 'superseded' | 'tombstoned'
  entity_ids?: string[]
  /** D25 §3.4：与 entity_ids 一一对应的身份块；K38 之前的后端没有 */
  entities?: ContactIdentity[]
  retention?: Retention | null
  retention_score?: number | null
  dormant?: boolean
  metadata?: {
    consolidation?: {
      narrative?: string
      generated_at?: string
      model?: string
    }
    [key: string]: unknown
  }
}

export interface MemoryListParams {
  role_id?: string
  page?: number
  pageSize?: number
  search?: string
  tags?: string[]
  sortBy?: 'createdAt' | 'updatedAt' | 'title'
  sortOrder?: 'asc' | 'desc'
  retention?: Retention
  include_dormant?: boolean
  /** G31 / K45：只列这些层（重复参数 layers=a&layers=b），total 按筛选后计算；K37 标记的 turn 事件只在含 event 时返回 */
  layers?: string[]
}

export type NarrativeStatus = 'pending' | 'running' | 'generated' | 'failed'

/**
 * K44：`GET /v1/memory/episodes/narrative-status?role_id=` 微故事回填进度。
 * pending 还在等微故事（含 running：其中正在写的几条，running ≤ pending）；failed 尝试次数用完；generated 已有
 */
export interface NarrativeBackfillStatus {
  pending: number
  generated: number
  failed: number
  running: number
  /** K47：最近一小时回填实际写成的条数；0 或没有时前端不估算剩余时间 */
  rate_per_hour?: number | null
  /**
   * v1.2 G36 目标契约（K47 尚未提供，待对齐）：回填因供应商 401 / 403 暂停时给出，没有暂停为 null。
   * reason 沿用审计 `memory_narrative_backfill` 的取值（llm_http_401 / llm_http_403），retry_at 是暂停结束、自动再试的时间。
   */
  paused?: NarrativeBackfillPause | null
}

export interface NarrativeBackfillPause {
  reason: 'llm_http_401' | 'llm_http_403' | string
  retry_at: string | null
}

export interface Episode {
  id: string
  summary: string
  narrative: string | null
  narrative_kind: string
  /**
   * G34 / Q21（目标契约，K44 补）：微故事回填状态。`failed` 是尝试次数用完仍没有微故事，界面标「摘录」；
   * pending / running 标「正在整理」。K44 之前没有这个字段，按「正在整理」显示
   */
  narrative_status?: NarrativeStatus | null
  occurred_at: string
  entity_ids: string[]
  /** D25 §3.4：与 entity_ids 一一对应的身份块；K38 之前的后端没有 */
  entities?: ContactIdentity[]
  importance: number
  retention_score: number | null
  dormant: boolean
  /** 星座下钻等无列表上下文的入口可能拿不到计数，此时为 null，界面显示「未提供」 */
  evidence_count: number | null
  promoted_semantic_count: number | null
  retention: Retention
  /** D24：来源；K34 之前的后端没有 */
  origins?: MemoryOrigin[]
}
export interface EpisodeParams {
  role_id: string
  before?: string
  limit?: number
  entity_id?: string
  include_dormant?: boolean
  occurred_after?: string
  occurred_before?: string
  importance_min?: number
  importance_max?: number
}
export interface EpisodePage {
  items: Episode[]
  next_cursor: string | null
  total_estimate: number
}
export interface Evidence {
  id: string
  memory_id: string
  occurred_at: string
  content: string
  entity_ids: string[]
}
export interface EvidencePage {
  items: Evidence[]
  total: number
  offset: number
  count: number
}
export interface MemoryTrace {
  memory: Memory
  path_types: ('extraction' | 'promotion')[]
  /** G31：narrative 是目标契约（与 /memory/episodes 同一投影），后端补上之前缺省，前端退回 summary */
  episodes: { id: string; summary: string; narrative?: string | null; narrative_status?: NarrativeStatus | null; created_at: string; dormant: boolean }[]
  events: Evidence[]
}

class MemoryService {
  private roleId: string | null = null

  /** D24：上下文只有角色；scope 由后端固定为 wechatauto，前端不传 */
  setRoleContext(context: { role_id: string } | null) {
    this.roleId = context?.role_id ?? null
  }

  async getMemoryList(params?: MemoryListParams, signal?: AbortSignal) {
    const role_id = params?.role_id ?? this.roleId
    if (!role_id) throw new Error('role_id is required for memory list')
    return listResult(await apiClient.get<Envelope<Page<Memory>>>(API_ENDPOINTS.memoryList, {
      params: { ...params, role_id }, paramsSerializer: { indexes: null }, signal
    }))
  }

  async getMemoryDetail(id: string, roleId?: string, signal?: AbortSignal) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for memory detail')
    return unwrap(await apiClient.get<Envelope<Memory>>(API_ENDPOINTS.memoryDetail(encodeURIComponent(id)), {
      params: { role_id }, signal
    }))
  }

  async createMemory(memory: Omit<Memory, 'id' | 'createdAt' | 'updatedAt'>) {
    const { role_id, title, content, tags, relatedMemories, layer, importance, confidence, entity_ids } = memory as any
    const finalRoleId = role_id ?? this.roleId
    if (!finalRoleId) throw new Error('role_id is required for memory creation')
    return unwrap(await apiClient.post<Envelope<Memory>>(API_ENDPOINTS.memoryCreate, {
      title, content, tags, relatedMemories, layer, importance, confidence, entity_ids
    }, { params: { role_id: finalRoleId } }))
  }

  async updateMemory(id: string, memory: Partial<Memory>) {
    const { role_id, title, content, tags, relatedMemories } = memory as any
    const finalRoleId = role_id ?? this.roleId
    if (!finalRoleId) throw new Error('role_id is required for memory update')
    return unwrap(await apiClient.put<Envelope<Memory>>(API_ENDPOINTS.memoryUpdate(encodeURIComponent(id)),
      { title, content, tags, relatedMemories },
      { params: { role_id: finalRoleId } }))
  }

  async deleteMemory(id: string, roleId?: string) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for memory deletion')
    return unwrap(await apiClient.delete<Envelope<{ deleted: boolean }>>(API_ENDPOINTS.memoryDelete(encodeURIComponent(id)), {
      params: { role_id }
    }))
  }

  async searchMemories(query: string, roleId?: string) {
    const role_id = roleId ?? this.roleId
    if (!role_id) throw new Error('role_id is required for memory search')
    return this.getMemoryList({ search: query, role_id })
  }

  async getEpisodes(params: EpisodeParams, signal?: AbortSignal): Promise<EpisodePage> {
    return unwrap(await apiClient.get<Envelope<EpisodePage>>(API_ENDPOINTS.memoryEpisodes, {
      params: { ...params, role_id: params.role_id, limit: Math.min(params.limit ?? 20, 20) }, signal
    }))
  }

  /** K44（v1.1.10）：微故事回填进度，供记忆页「还有 N 条记忆正在整理」 */
  async getNarrativeStatus(roleId: string, signal?: AbortSignal): Promise<NarrativeBackfillStatus> {
    return unwrap(await apiClient.get<Envelope<NarrativeBackfillStatus>>(API_ENDPOINTS.memoryNarrativeStatus, {
      params: { role_id: roleId }, signal
    }))
  }

  async getEpisodeEvidence(id: string, roleId: string, offset = 0, signal?: AbortSignal): Promise<EvidencePage> {
    return unwrap(await apiClient.get<Envelope<EvidencePage>>(API_ENDPOINTS.memoryEvidence(encodeURIComponent(id)), {
      params: { role_id: roleId, limit: 500, offset }, signal
    }))
  }

  async getMemoryTrace(id: string, roleId: string, signal?: AbortSignal): Promise<MemoryTrace> {
    return unwrap(await apiClient.get<Envelope<MemoryTrace>>(API_ENDPOINTS.memoryTrace(encodeURIComponent(id)), {
      params: { role_id: roleId, }, signal
    }))
  }
}

export const memoryService = new MemoryService()
