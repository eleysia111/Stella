import { ERROR_CODE_COPY, errorCopy } from './errors'

/** 后端包络只在 service 层适配，保持现有 store 的数组/对象契约。 */
export interface Envelope<T> {
  success: boolean
  data: T
  error: { code: string; message: string } | null
  meta: Record<string, unknown>
}

/** 伴侣状态端点使用的包络 (status/data/code/message) */
export interface StatusEnvelope<T> {
  status: 'ok' | 'error'
  data?: T
  code?: string
  message?: string
}

export interface Page<T> {
  items: T[]
  total: number
  page: number
  pageSize: number
}

export interface RequestFailure {
  status: number | null
  code: string
  message: string
  /** 处理建议，按 code 登记，可能为空 */
  hint?: string
  requestId?: string
  details?: Record<string, unknown>
}

export function unwrap<T>(response: Envelope<T>): T {
  if (!response.success) {
    const error = new Error(response.error?.message || 'API request failed')
    Object.assign(error, { code: response.error?.code, requestId: response.meta?.request_id })
    throw error
  }
  return response.data
}

export function unwrapStatus<T>(response: StatusEnvelope<T>): T {
  if (response.status !== 'ok' || !response.data) {
    const error = new Error(response.message || 'Companion status request failed')
    Object.assign(error, { code: response.code })
    throw error
  }
  return response.data
}

export function listResult<T>(response: Envelope<Page<T>>) {
  const page = unwrap(response)
  return { ...response, ...page, data: page.items }
}

export function isCanceled(error: unknown): boolean {
  const value = error as { code?: string; name?: string } | null
  return value?.code === 'ERR_CANCELED' || value?.name === 'AbortError'
}

/**
 * 只提取状态与白名单标识，绝不复制 Axios config/headers 或上游正文。
 * 文案按 error.code 选（见 ./errors），后端 message 不直接展示：统一包络里它只是通用说明。
 */
export function requestFailure(error: unknown): RequestFailure {
  const value = error as {
    code?: string; requestId?: string
    response?: { status?: number; data?: { error?: { code?: string; details?: unknown }; meta?: { request_id?: string } } }
  } | null
  const status = value?.response?.status ?? null
  const code = value?.response?.data?.error?.code ?? value?.code ?? 'NETWORK_ERROR'
  // details 只透出后端显式提供的结构化字段（如 current_day_key），供调用方据此自愈
  const details = value?.response?.data?.error?.details
  // D24 §6.1：迁移失败时角色数据接口回 503 SERVICE_UNAVAILABLE，真正的原因在 details.reason_code（不新增错误码）
  const reason = (details as { reason_code?: unknown } | null | undefined)?.reason_code
  const copy = code === 'SERVICE_UNAVAILABLE' && reason === 'DATA_UPGRADE_FAILED' ? errorCopy(reason, status) : errorCopy(code, status)

  return {
    status, code, message: copy.message,
    ...(copy.hint ? { hint: copy.hint } : {}),
    requestId: value?.response?.data?.meta?.request_id ?? value?.requestId,
    ...(details && typeof details === 'object' ? { details: details as Record<string, unknown> } : {})
  }
}

/**
 * 「详情」里的 status：有 HTTP 状态码就写码；没有状态码但 code 是登记过的业务码（例如后台任务失败带回的
 * WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE），说明请求本身到了服务端，不写 network，返回 null 由调用方省略；
 * 其余才是真的连不上（v1.1.10 G34：渠道启动失败时详情误写 `status network`）。
 */
export function failureStatusLabel(failure: Pick<RequestFailure, 'status' | 'code'>): string | null {
  if (failure.status !== null) return String(failure.status)
  return ERROR_CODE_COPY[failure.code] ? null : 'network'
}

export function failureText(error: unknown): string {
  const failure = requestFailure(error)
  const status = failureStatusLabel(failure)
  return `${failure.message} [${status ? `${status} / ` : ''}${failure.code}]${failure.requestId ? ` request_id=${failure.requestId}` : ''}`
}
