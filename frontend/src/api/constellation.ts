/**
 * B4 记忆星图只读 API
 *
 * 契约：docs/B4-CONSTELLATION-CONTRACT.md
 *   GET /v1/memory/constellation?role_id&limit&include_dormant（D24：不再传 scope_id）
 *
 * 坐标由 stable_hash_v1 稳定派生，仅作视觉散布；semantic_proximity 恒为 false，
 * 不得把空间距离表述为语义相似度或聚类结论。
 */
import { apiClient } from './client'
import { Envelope, unwrap } from './response'

export type ConstellationLayer =
  | 'event'
  | 'episodic'
  | 'semantic'
  | 'core_profile'
  | 'procedural'
  | 'belief'
  | 'session'

export type ConstellationVisualKind = 'star' | 'planet' | 'dust'
export type ConstellationDrilldown = 'evidence' | 'trace' | 'none'
export type EdgeKind = 'consolidation' | 'promotion' | 'extraction'

export interface ConstellationNode {
  id: string
  layer: ConstellationLayer
  visual_kind: ConstellationVisualKind
  /** 归一化球面坐标 [-1, 1] */
  x: number
  y: number
  z: number
  glow_weight: number
  importance: number
  confidence: number
  retention_score: number | null
  retention: 'short' | 'mid' | 'long'
  dormant: boolean
  entity_ids: string[]
  occurred_at: string
  label: string
  drilldown: ConstellationDrilldown
}

export interface ConstellationEdge {
  id: string
  kind: EdgeKind
  source: string
  target: string
}

export interface ConstellationData {
  nodes: ConstellationNode[]
  edges: ConstellationEdge[]
  total_estimate: number
  truncated: boolean
  edge_total_estimate: number
  edges_truncated: boolean
  layout: {
    version: 'stable_hash_v1'
    semantic_proximity: boolean
  }
}

export interface ConstellationParams {
  roleId: string
  limit?: number
  includeDormant?: boolean
}

export async function getConstellation(
  params: ConstellationParams,
  signal?: AbortSignal
): Promise<ConstellationData> {
  const { roleId, limit = 300, includeDormant = false } = params
  return unwrap(
    await apiClient.get<Envelope<ConstellationData>>('/v1/memory/constellation', {
      params: {
        role_id: roleId,
        limit: Math.min(Math.max(limit, 1), 500),
        include_dormant: includeDormant
      },
      signal
    })
  )
}
