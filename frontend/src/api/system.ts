/**
 * 系统状态与重启（返工文档 N5 / R10）。
 * 契约：docs/BACKEND-REWORK-2026-11-07.md N5；任务轮询沿用 N2 的 `GET /v1/system/jobs/{job_id}`。
 * 后端交付前只有 fixture 实现，真实后端会回 404，由页面按错误态展示，不在这里兜底。
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, unwrap } from './response'
import type { JobState } from '@/utils/jobs'

export interface OnboardingState {
  backend_ok: boolean
  /** 有使用中的供应商 + 已选模型 + 最近一次生成测试通过 + 已被 Core 应用 */
  provider_ready: boolean
  role_ready: boolean
  companion_active: boolean
  /** 入门是否完成过。完成后保持为 true，之后某一步失效只在控制台提醒，不退回入门页 */
  complete: boolean
}

export interface PendingRestartItem {
  kind: string
  role_id?: string | null
  /** 中文，前端直接显示 */
  label: string
  since: string
}

export interface BlockedChannel {
  channel_id: string
  channel_kind: string
  reason_code: string
  /** 中文，前端直接显示 */
  message: string
}

/** N2 契约 §7：所有启用的入站渠道都能在切换期间暂存或补拉消息时才可切换 */
export interface RoleSwitchCapability {
  supported: boolean
  blocked_channels: BlockedChannel[]
}

export interface SystemState {
  active_role_id: string | null
  setup_required: boolean
  onboarding: OnboardingState
  pending_restart: PendingRestartItem[]
  last_backup_at: string | null
  /** N2 契约 §7：唯一 lifecycle 锁下正在运行的重启或切换任务；刷新后据此续上轮询。旧后端没有该字段 */
  current_task?: JobState | null
  role_switch_capability?: RoleSwitchCapability
  /** D24 §6.1：数据升级（私聊群聊按人合并）的结果；K34 之前的后端没有 */
  data_upgrade?: DataUpgradeState
}

export interface DataUpgradeState {
  state: 'ok' | 'failed'
  migration: string
  /** 异常类名，不含数据 */
  error_type: string | null
  failed_at: string | null
}

export interface JobAccepted {
  job_id: string
  estimated_seconds: number
}

class SystemService {
  async getState(signal?: AbortSignal): Promise<SystemState> {
    return unwrap(await apiClient.get<Envelope<SystemState>>(API_ENDPOINTS.systemState, { signal }))
  }

  /** 202 + job_id；进度用 getJob 轮询，成功后 pending_restart 由后端清空 */
  async restart(): Promise<JobAccepted> {
    return unwrap(await apiClient.post<Envelope<JobAccepted>>(API_ENDPOINTS.systemRestart, {}))
  }

  async getJob(jobId: string, signal?: AbortSignal): Promise<JobState> {
    return unwrap(await apiClient.get<Envelope<JobState>>(API_ENDPOINTS.systemJob(encodeURIComponent(jobId)), { signal }))
  }
}

export const systemService = new SystemService()
