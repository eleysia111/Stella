/**
 * 诊断日志（返工文档 N6 目标契约）。
 *
 * 运行日志与操作日志合并成一个列表，按时间倒序，靠 `stream` 区分：
 * - runtime：`{id, occurred_at, stream, source, level, message, request_id?, detail}`
 * - audit：  `{id, occurred_at, stream, action, detail}`（现有 audit_log 的动作，没有 message）
 * 筛选（source / level / q / before_id）一律交给后端，这里不做前端过滤（参数形状见返工文档 N6「前端 F8 补充」）。
 * 现有后端只有 audit 且字段是 `occurredAt`，不符合契约的条目会被丢弃并计数，不猜字段。
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, unwrap } from './response'
import { fetchApiBlob, openApiEventStream } from './transport'
import { AI_FAILURE_EVENTS, AUDIT_ACTION_LABELS, aiFailureStepLabel, describeFieldPath, runtimeEventLabel } from './logEventLabels'
import { fieldLabel } from '@/components/studio/generation/labels'
import type { TailStreamHandlers } from '@/utils/logTail'
import { sendLogSummary } from '@/utils/sendDiagnostics'
import { logDetailMessage } from '@/utils/logDetailText'

export type LogLevel = 'debug' | 'info' | 'warn' | 'error'
export type LogSource = 'api' | 'core' | 'provider' | 'channel'

export interface RuntimeLogEntry {
  id: number
  occurred_at: string
  stream: 'runtime'
  source: LogSource
  level: LogLevel
  message: string
  request_id?: string | null
  detail: Record<string, unknown>
}

export interface AuditLogEntry {
  id: number
  occurred_at: string
  stream: 'audit'
  action: string
  detail: Record<string, unknown>
}

export type LogEntry = RuntimeLogEntry | AuditLogEntry

export interface LogPage {
  items: LogEntry[]
  total: number
  /** 不符合契约而被丢弃的条数；大于 0 时页面要说明，不能当作「没有日志」 */
  rejected: number
}

export const LOG_LEVEL_LABELS: Record<LogLevel, string> = {
  debug: '调试',
  info: '信息',
  warn: '警告',
  error: '错误'
}

export const LOG_SOURCE_LABELS: Record<LogSource, string> = {
  api: '本地服务',
  core: 'Core',
  provider: '模型供应商',
  channel: '消息通道'
}

/** 动作名取自 DIAGNOSTICS-LOGS-CONTRACT.md 的 audit-actions 清单；清单外的后端统一返回 redacted */
const ACTION_LABELS: Record<string, string> = { ...AUDIT_ACTION_LABELS, redacted: '已隐藏的操作' }

/** 未登记的动作原样显示，不翻译成猜测的中文 */
export const auditActionLabel = (action: string) => ACTION_LABELS[action] ?? action

/** 与 StellaBadge 的 status 取值一致；null 用中性色 */
export type LogTone = 'info' | 'warning' | 'error' | null

export interface LogEntryView {
  badge: string
  tone: LogTone
  source: string
  message: string
  /** 错误级别 / 失败动作：行左侧加红色竖条（规划 §5.8） */
  isError: boolean
}

const LEVEL_TONE: Record<LogLevel, LogTone> = { debug: null, info: 'info', warn: 'warning', error: 'error' }

/** AI 失败事件（D13）带上步骤和出错的字段：「生成的候选没通过校验 · 第 8 步 节日与特殊时期 · 特殊时期第 2 段的日期」 */
function runtimeMessage(entry: RuntimeLogEntry): string {
  // G29：事件名说不清的两类（主动消息为什么停、被隐藏的事件是哪一步）按 detail 整句替换
  const whole = logDetailMessage(entry.message, entry.detail)
  if (whole) return whole
  const label = runtimeEventLabel(entry.message)
  // G28：微信发送失败与核对带上停在哪一步、哪项检查、核对结果
  const send = sendLogSummary(entry.message, entry.detail)
  if (send) return `${label} · ${send}`
  if (!AI_FAILURE_EVENTS.has(entry.message)) return label
  const step = aiFailureStepLabel(entry.message, entry.detail.step)
  const field = typeof entry.detail.field === 'string' && entry.detail.field ? describeFieldPath(entry.detail.field, fieldLabel) : null
  return [label, step, field].filter(Boolean).join(' · ')
}

/** 列表行的展示字段；控制台「最近操作」与诊断页日志共用 */
export function describeLogEntry(entry: LogEntry): LogEntryView {
  if (entry.stream === 'runtime') {
    return {
      badge: LOG_LEVEL_LABELS[entry.level],
      tone: LEVEL_TONE[entry.level],
      source: LOG_SOURCE_LABELS[entry.source] ?? entry.source,
      message: runtimeMessage(entry),
      isError: entry.level === 'error'
    }
  }
  const failed = entry.action.endsWith('_failed')
  return {
    badge: '操作',
    tone: failed ? 'error' : null,
    source: '操作日志',
    // D26：自然收尾的审计按 detail 整句替换
    message: logDetailMessage(entry.action, entry.detail)
      ?? [auditActionLabel(entry.action), sendLogSummary(entry.action, entry.detail)].filter(Boolean).join(' · '),
    isError: failed
  }
}

export function parseEntry(value: unknown): LogEntry | null {
  const item = value as Record<string, unknown> | null
  if (!item || typeof item !== 'object') return null
  if (typeof item.id !== 'number' || typeof item.occurred_at !== 'string') return null
  const detail = item.detail && typeof item.detail === 'object' ? (item.detail as Record<string, unknown>) : {}
  if (item.stream === 'runtime' && typeof item.level === 'string' && item.level in LOG_LEVEL_LABELS
    && typeof item.source === 'string' && typeof item.message === 'string') {
    return {
      id: item.id,
      occurred_at: item.occurred_at,
      stream: 'runtime',
      source: item.source as LogSource,
      level: item.level as LogLevel,
      message: item.message,
      request_id: typeof item.request_id === 'string' ? item.request_id : null,
      detail
    }
  }
  if (item.stream === 'audit' && typeof item.action === 'string') {
    return { id: item.id, occurred_at: item.occurred_at, stream: 'audit', action: item.action, detail }
  }
  return null
}

/** 日志来源筛选：不传为全部（N6） */
export type LogStreamFilter = 'runtime' | 'audit'

export interface LogQuery {
  source?: LogStreamFilter | null
  /** 只作用于运行日志；传了就不返回操作日志（前端 F8 补充） */
  levels?: LogLevel[]
  q?: string
}

/** 筛选参数一律交给后端；空值不传，level 用逗号分隔 */
export function logQueryParams(query: LogQuery): Record<string, string> {
  const params: Record<string, string> = {}
  if (query.source) params.source = query.source
  if (query.levels?.length && query.source !== 'audit') params.level = query.levels.join(',')
  const q = query.q?.trim()
  if (q) params.q = q
  return params
}

/** SSE 的 data 是一条日志的 JSON；解析失败或不合契约返回 null */
export function parseLogEvent(data: string): LogEntry | null {
  try {
    return parseEntry(JSON.parse(data))
  } catch {
    // data 不是 JSON：按不合契约计数，不抛到流处理里中断后续事件
    return null
  }
}

function toPage(data: { items?: unknown[]; total?: unknown }): LogPage {
  const items: LogEntry[] = []
  let rejected = 0
  for (const raw of data.items ?? []) {
    const entry = parseEntry(raw)
    if (entry) items.push(entry)
    else rejected++
  }
  return { items, total: typeof data.total === 'number' ? data.total : items.length, rejected }
}

export type SelfCheckStatus = 'ok' | 'warn' | 'error'

export interface SelfCheck {
  key: string
  label: string
  status: SelfCheckStatus
  message: string
  suggestion: string | null
}

export interface SelfCheckResult {
  ranAt: string | null
  localOnly: boolean
  checks: SelfCheck[]
  /** 不符合契约而丢弃的检查项条数 */
  rejected: number
}

const CHECK_STATUSES: SelfCheckStatus[] = ['ok', 'warn', 'error']

function parseCheck(value: unknown): SelfCheck | null {
  const item = value as Record<string, unknown> | null
  if (!item || typeof item !== 'object') return null
  if (typeof item.key !== 'string' || typeof item.label !== 'string' || typeof item.message !== 'string') return null
  if (!CHECK_STATUSES.includes(item.status as SelfCheckStatus)) return null
  return {
    key: item.key,
    label: item.label,
    status: item.status as SelfCheckStatus,
    message: item.message,
    suggestion: typeof item.suggestion === 'string' && item.suggestion ? item.suggestion : null
  }
}

export type ExportSource = LogStreamFilter | 'all'

export interface ExportQuery {
  source: ExportSource
  /** 带时区偏移的 ISO 时间；null 表示不限 */
  from: string | null
  to: string | null
}

class DiagnosticsService {
  /** 最近的 N 条（两类日志合并，后端按时间倒序） */
  async listRecentLogs(pageSize: number, signal?: AbortSignal): Promise<LogPage> {
    return this.listLogs({}, { pageSize }, signal)
  }

  /** 分页读日志；beforeId 用于往上翻历史，不随新日志漂移 */
  async listLogs(query: LogQuery, page: { pageSize: number; beforeId?: number | null }, signal?: AbortSignal): Promise<LogPage> {
    const params: Record<string, string | number> = { page: 1, pageSize: page.pageSize, ...logQueryParams(query) }
    if (page.beforeId !== undefined && page.beforeId !== null) params.before_id = page.beforeId
    const data = unwrap(await apiClient.get<Envelope<{ items: unknown[]; total: number }>>(API_ENDPOINTS.diagnosticsLogs, {
      params,
      signal
    }))
    return toPage(data)
  }

  /** 打开实时日志流（fetch 版 SSE，带鉴权头）；重连与降级参数由 utils/logTail 给出 */
  openLogStream(query: LogQuery, handlers: TailStreamHandlers) {
    const search = new URLSearchParams(logQueryParams(query)).toString()
    return openApiEventStream(`${API_ENDPOINTS.diagnosticsLogsStream}${search ? `?${search}` : ''}`, {
      lastEventId: handlers.lastEventId,
      delays: handlers.delays,
      maxRetries: handlers.maxRetries,
      onEvent: handlers.onEvent,
      onStateChange: handlers.onStateChange,
      onDegrade: handlers.onDegrade
    })
  }

  /** 本机自检；形状不符合「前端 F8 补充」的项丢弃并计数 */
  async runSelfCheck(): Promise<SelfCheckResult> {
    const data = unwrap(await apiClient.post<Envelope<Record<string, unknown>>>(API_ENDPOINTS.diagnosticsRun, {}))
    const checks: SelfCheck[] = []
    let rejected = 0
    if (Array.isArray(data.checks)) {
      for (const raw of data.checks) {
        const check = parseCheck(raw)
        if (check) checks.push(check)
        else rejected++
      }
    } else if (data.checks && typeof data.checks === 'object') {
      // 现有后端的 {database: "ok"} 形状：不按字符串猜状态，整体计为不合契约
      rejected = Object.keys(data.checks).length
    }
    return {
      ranAt: typeof data.ran_at === 'string' ? data.ran_at : null,
      localOnly: data.local_only === true,
      checks,
      rejected
    }
  }

  /** 导出日志文件；文件名优先用 Content-Disposition */
  async exportLogs(query: ExportQuery, signal?: AbortSignal) {
    const params: Record<string, string> = { source: query.source }
    if (query.from) params.from = query.from
    if (query.to) params.to = query.to
    return fetchApiBlob(`${API_ENDPOINTS.diagnosticsExport}?${new URLSearchParams(params).toString()}`, { signal })
  }
}

export const diagnosticsService = new DiagnosticsService()
