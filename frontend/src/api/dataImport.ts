/**
 * 一次性导入已有 `D:\stella` 数据（v1.1 G5）。契约：docs/N8-WECHATAUTO-CONTRACT.md §7（第三稿）。
 * 形状以后端 K4b 源码为准：backend/app/api/v1/routes/data_imports.py、backend/app/data_import.py。
 *
 * - 预览只读：源目录复制成快照，按数据表统计 new / duplicate / conflict，不写目标
 * - 提交带 preview_id、confirm_token、confirm_source_dir，只返回 job_id 和 status；后台 job 在一个事务里导入
 * - 只进入用户确认的一个角色；任何冲突让整个 job 失败并全量回滚；源目录永不改写
 * - 成功的导入可以撤销（§7 第 5 条）：只删这次插入的行，内容相同而跳过的不动
 */

import { apiClient } from './client'
import { Envelope, unwrap } from './response'

/** D24 §8：私聊和群聊都并入同一个范围 wechatauto（同一个人只有一份记忆） */
export type TargetScope = 'wechatauto'

/**
 * scope 行的状态（resolve_scopes）：
 * identity 前缀是 wechatauto，直接并入；confirmed 用户已确认并入；required 需要用户确认并入（D24 §8：确认的是「并入这个角色」，不再选目标范围）；
 * not_importable 不是 `<前缀>-private|group`，不导入；not_selected 指定了 target_scope_id，这一行不在其中
 */
export type ScopeMapping = 'identity' | 'confirmed' | 'required' | 'not_importable' | 'not_selected'

export interface ScopeRow {
  source_scope: string
  rows: number
  kind: 'private' | 'group' | null
  target_scope: TargetScope | null
  mapping: ScopeMapping
}

export interface TableCounts {
  new: number
  duplicate: number
  conflict: number
}

export interface TableRow extends TableCounts {
  table: string
}

export interface TableConflict {
  table: string
  count: number
}

/** 预览不能提交的原因 */
export type BlockingCode = 'SCOPE_MAPPING_REQUIRED' | 'NO_IMPORTABLE_SCOPE' | 'SOURCE_ROLE_EMPTY' | 'CONFLICT'

export interface ImportPreview {
  preview_id: string
  confirm_token: string
  format: 'stella-v1'
  source_revision: string
  target_role_id: string
  expires_at: string
  scopes: ScopeRow[]
  /** 已映射的 scope 里各角色的行数；role_id 为 null 是没有归属的记忆 */
  roles: { role_id: string | null; rows: number }[]
  tables: TableRow[]
  totals: TableCounts
  /** 内容相同、将幂等跳过的行数（N8 §7 第 2 条）；等于 totals.duplicate */
  deduplicated_count: number
  conflicts: TableConflict[]
  /** 源数据里有、但永远不导入的表（任务队列、待发消息、按天推导的状态、元数据……） */
  skipped_tables: string[]
  blocking: BlockingCode[]
  can_import: boolean
}

export interface PreviewRequest {
  source_dir: string
  format: 'stella-v1'
  target_role_id: string
  /** 前缀不是 wechatauto 时，用户确认并入的源 scope（值一律为 wechatauto，D24 §8） */
  scope_mapping?: Record<string, TargetScope>
}

export type ImportJobStatus = 'pending' | 'running' | 'succeeded' | 'failed'
export type ImportJobStage = 'queued' | 'validating' | 'importing' | 'completed' | 'failed'

export interface ImportJobError {
  code: string
  reason_code: string
  table?: string
  count?: number
}

export interface ImportJob {
  job_id: string
  status: ImportJobStatus
  stage: ImportJobStage
  error: ImportJobError | null
  /** 失败时事务已回滚为 true；成功后被撤销也为 true（此时 rolled_back_at 有值） */
  rolled_back: boolean
  created_at: string
  updated_at: string
  source_revision: string | null
  target_role_id: string | null
  scope_mapping: Record<string, TargetScope> | null
  imported_at: string | null
  rolled_back_at: string | null
  counts: Record<string, TableCounts> | null
  totals: TableCounts | null
  conflicts: TableConflict[] | null
  /**
   * 内容相同、幂等跳过的行数（N8 §7 第 2 条）。成功时等于 totals.duplicate；失败回滚为 0；
   * 排队和进行中为 null；进程重启后恢复的 job 从审计读回（更早的审计里可能没有，为 null）
   */
  deduplicated_count: number | null
  recovered_after_process_restart: boolean | null
}

class DataImportService {
  async preview(body: PreviewRequest, signal?: AbortSignal): Promise<ImportPreview> {
    return unwrap(await apiClient.post<Envelope<ImportPreview>>('/v1/data-imports/preview', body, { signal }))
  }

  /** 202，只有 job_id 和 status；进度用 getJob 轮询到终态 */
  async commit(preview: ImportPreview, sourceDir: string): Promise<{ job_id: string; status: ImportJobStatus }> {
    return unwrap(await apiClient.post<Envelope<{ job_id: string; status: ImportJobStatus }>>('/v1/data-imports', {
      preview_id: preview.preview_id,
      confirm_token: preview.confirm_token,
      confirm_source_dir: sourceDir
    }))
  }

  async getJob(jobId: string, signal?: AbortSignal): Promise<ImportJob> {
    return unwrap(await apiClient.get<Envelope<ImportJob>>(`/v1/data-imports/${encodeURIComponent(jobId)}`, { signal }))
  }

  /** 撤销一次成功的导入，返回更新后的 job */
  async rollback(jobId: string): Promise<ImportJob> {
    return unwrap(await apiClient.post<Envelope<ImportJob>>(`/v1/data-imports/${encodeURIComponent(jobId)}/rollback`))
  }
}

export const dataImportService = new DataImportService()

/** 绝对路径：Windows 盘符（D:\ 或 D:/）或 UNC；只做输入提示，最终以后端校验为准 */
export function isAbsoluteSourceDir(value: string) {
  const text = value.trim()
  return /^[A-Za-z]:[\\/]/.test(text) || /^\\\\[^\\]+\\[^\\]+/.test(text)
}

/** 表名的中文，按后端 IMPORTED_TABLES 与 NOT_IMPORTED 逐张对照；没列到的表原样显示 */
export const TABLE_LABELS: Record<string, string> = {
  memories: '记忆',
  commitments: '约定',
  conversation_messages: '对话消息',
  conversation_context_summaries: '对话摘要',
  emotion_events: '情绪事件',
  emotion_states: '情绪状态',
  mood_daily: '每日心境',
  relationship_tier_state: '关系阶段',
  tier_transition: '关系阶段变化',
  beliefs: '认知',
  relationships: '社交关系',
  relationship_evidence: '关系依据',
  belief_projection_events: '认知变化记录',
  events: '事件',
  memory_entities: '记忆里的人物',
  memory_retention: '记忆保留状态',
  facts: '事实',
  vector_index: '检索索引',
  vector_representations: '向量表示',
  consolidation_sources: '记忆整理来源',
  memory_promotions: '记忆升级记录',
  extraction_jobs: '记忆抽取队列',
  consolidation_jobs: '记忆整理队列',
  memory_promotion_jobs: '记忆升级队列',
  memory_promotion_scope_state: '记忆升级进度',
  conversation_inbox: '待处理收件箱',
  proactive_share_events: '待发的主动分享',
  proactive_daily_usage: '主动分享每日用量',
  world_day_plan: '当天日程',
  world_day_generation: '日程生成记录',
  mood_role_daily: '角色每日心境',
  mood_role_expression_budget: '心境表达额度',
  mood_role_expressions: '心境表达记录',
  audit_log: '审计日志',
  index_meta: '索引元数据',
  vector_index_meta: '向量索引元数据',
  role_context_roles: '角色上下文登记',
  role_scope_bindings: '角色与范围绑定',
  role_scope_contract_migrations: '范围契约迁移记录',
  service_checkpoints: '服务检查点'
}

export const tableLabel = (table: string) => TABLE_LABELS[table] ?? table
