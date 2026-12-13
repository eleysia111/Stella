/**
 * 系统状态 API 服务
 *
 * 健康检查按返工文档 R4 的目标契约：每项 `{status, message, checked_at}`，含 `llm` 项。
 * 统计按 R5：`roles` 是角色注册表数量，不再有 `calls`。
 * 请求失败照常抛出，不再用全 offline 冒充真实状态（那会让健康灯显示假状态）。
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, unwrap } from './response'

export type HealthStatus = 'ok' | 'warn' | 'error' | 'offline' | 'unknown'

export const HEALTH_KEYS = ['api', 'database', 'cache', 'network', 'llm'] as const
export type HealthKey = (typeof HEALTH_KEYS)[number]

export const HEALTH_LABELS: Record<HealthKey, string> = {
  api: '服务',
  database: '数据库',
  cache: '缓存',
  network: '网络',
  llm: '模型'
}

/** 健康灯旁边的状态文字；状态不能只靠颜色表达 */
export const HEALTH_STATUS_TEXT: Record<HealthStatus, string> = {
  ok: '正常',
  warn: '注意',
  error: '故障',
  offline: '未启用',
  unknown: '未知'
}

export interface HealthItem {
  status: HealthStatus
  message: string
  checked_at: string | null
}

/**
 * 某一项为 undefined：后端没有返回这一项（R4 允许去掉做不了真实检查的项），界面显示「未提供」。
 * 形状不符合契约的项（例如旧后端的纯字符串）归为 unknown 并说明，不按字符串猜状态。
 */
export type SystemHealth = Partial<Record<HealthKey, HealthItem>>

export interface SystemStats {
  totalMemories: number | null
  totalContacts: number | null
  totalRoles: number | null
  uptime: number | null
}

export interface SystemInfo {
  apiVersion: string | null
  /** 前端 F8 补充：Core 版本与数据库路径，用于「关于」里一键复制报问题 */
  coreVersion: string | null
  databasePath: string | null
  coreConnected: boolean | null
  roleId: string | null
  database: string | null
}

const STATUSES: HealthStatus[] = ['ok', 'warn', 'error', 'offline', 'unknown']

export function parseHealthItem(value: unknown): HealthItem {
  const item = value as Partial<HealthItem> | null
  if (item && typeof item === 'object' && STATUSES.includes(item.status as HealthStatus)) {
    return {
      status: item.status as HealthStatus,
      message: typeof item.message === 'string' ? item.message : '',
      checked_at: typeof item.checked_at === 'string' ? item.checked_at : null
    }
  }
  return { status: 'unknown', message: '后端返回的格式不符合健康检查契约', checked_at: null }
}

export function parseHealth(data: Record<string, unknown>): SystemHealth {
  const health: SystemHealth = {}
  for (const key of HEALTH_KEYS) {
    if (key in data) health[key] = parseHealthItem(data[key])
  }
  return health
}

const count = (value: unknown) => (typeof value === 'number' && Number.isFinite(value) ? value : null)

class StatusService {
  async getHealth(signal?: AbortSignal): Promise<SystemHealth> {
    return parseHealth(unwrap(await apiClient.get<Envelope<Record<string, unknown>>>(API_ENDPOINTS.health, { signal })))
  }

  /** 缺字段给 null（显示「—」），不拿 0 冒充 */
  async getStats(signal?: AbortSignal): Promise<SystemStats> {
    const data = unwrap(await apiClient.get<Envelope<Record<string, unknown>>>(API_ENDPOINTS.systemStats, { signal }))
    return {
      totalMemories: count(data.memories),
      totalContacts: count(data.contacts),
      totalRoles: count(data.roles),
      uptime: count(data.uptime)
    }
  }

  /** 缺字段给 null（显示「—」）；失败照常抛出 */
  async getSystemInfo(signal?: AbortSignal): Promise<SystemInfo> {
    const data = unwrap(await apiClient.get<Envelope<Record<string, unknown>>>(API_ENDPOINTS.systemInfo, { signal }))
    const text = (value: unknown) => (typeof value === 'string' && value ? value : null)
    return {
      apiVersion: text(data.apiVersion),
      coreVersion: text(data.coreVersion),
      databasePath: text(data.databasePath),
      coreConnected: typeof data.coreConnected === 'boolean' ? data.coreConnected : null,
      roleId: text(data.roleId),
      database: text(data.database)
    }
  }
}

export const statusService = new StatusService()
