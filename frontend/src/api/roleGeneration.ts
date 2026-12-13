/**
 * 角色生成链（v1.1 G2）的 API。契约：docs/B5-ROLE-GENERATION-CONTRACT.md（`codex/backend-v11-contracts` 第二稿，
 * 用户 11-15 验收）+ docs/V1.1-PLAN.md §4.2 D5（每步保留最近 3 个候选，11-16 裁决）。
 * 响应形状对齐后端实现 `codex/v11-k2-generation` 的 backend/app/role_generation.py（session_view、_candidate_view）。
 *
 * - 模型只产候选（saved:false），用户采纳后才算设定；采纳上游会让依赖它的已采纳步骤变 stale
 * - 所有写操作带 operation_id；生成和写包可能返回 202 in_progress，用同一请求稍后重发，直到终态
 * - 第十步不是服务端的一个 step：assemble 只出预览（saved:false），apply 才写包，写包不自动转正、不启用
 */

import { apiClient } from './client'
import { Envelope, unwrap } from './response'

export const GENERATION_STEPS = [
  'appearance',
  'personality',
  'history',
  'speaking_style',
  'tone',
  'places',
  'rhythm',
  'festivals',
  'people'
] as const

export type GenerationStepName = (typeof GENERATION_STEPS)[number]
export type GenerationStepStatus = 'empty' | 'accepted' | 'stale'
export type GenerationOrigin = 'llm' | 'user_edited' | 'user'
export type GenerationAction = 'generate' | 'accept' | 'keep'
export type GenerationSourceKind = 'text' | 'keywords' | 'image' | 'mixed'

/** 候选内容是按步骤固定 schema 的 JSON（契约 §5）；前端按通用结构展示与编辑，不在这里重复 schema */
export type GenerationContent = Record<string, unknown>

/** 第 9 步只能由用户提供人物（契约 §5.4）；字段对齐后端 generation_schema.people */
export interface GenerationPerson {
  name: string
  relation: string
  encounterable: boolean
  anchors?: string[]
  residence?: string
  traits?: string[]
  do_not_say?: string[]
}

export interface GenerationCandidate {
  candidate_id: string
  step: GenerationStepName
  content: GenerationContent
  depends_on: Partial<Record<GenerationStepName, number>>
  prompt_version: string
  schema_version: number | string
  exemplar_version: string
  provider_id: string
  model: string
  expires_at: string
  source: 'llm'
  saved: false
  /** D7（K9）：由附带的一次性图片生成时给出 "sha256:…" */
  source_image?: string
}

export interface GenerationStepView {
  step: GenerationStepName
  index: number
  title: string
  status: GenerationStepStatus
  revision: number
  origin: GenerationOrigin | null
  content: GenerationContent | null
  depends_on: Partial<Record<GenerationStepName, number>>
  dependencies: GenerationStepName[]
  optional: boolean
  ready: boolean
  /** 生成时必须带上的依赖版本；依赖没采纳完时为 null */
  required_depends_on: Partial<Record<GenerationStepName, number>> | null
  prompt_version: string | null
  /** D7（K9）：采纳的候选由附带图片生成时记下的图片摘要 */
  source_image?: string
  /** 最新的未采纳候选（与 K2 实现同名） */
  candidate: GenerationCandidate | null
  /** D5：最近 3 个未采纳候选，新的在前；已采纳的不计入。后端第三稿交付前可能缺省，按 [candidate] 处理 */
  candidates?: GenerationCandidate[]
  actions: GenerationAction[]
}

export interface GenerationSource {
  kind: GenerationSourceKind
  text: string
  keywords: string[]
  image: string | null
}

export interface GenerationSession {
  exists: true
  session_id: string
  role_id: string
  prompt_version: string
  revision: number
  source: GenerationSource
  steps: GenerationStepView[]
  can_assemble: boolean
  /** 已有角色包时，生成链是整体改写；included = 原包作为参考，unavailable = 原包无法读取 */
  existing_reference: 'included' | 'unavailable' | null
  last_applied: { preview_revision: string; operation_id: string; applied_at: string } | null
  created_at: string
  updated_at: string
}

export interface GenerationAcceptResult extends GenerationSession {
  accepted_step: GenerationStepName
  origin: GenerationOrigin
  stale_steps: GenerationStepName[]
  saved: true
  runtime_files_changed: false
}

/** 契约 §8 的问题定位：step 可为 assembly / avatar 等非 step 名 */
export interface GenerationIssue {
  step: string
  field: string
  code: string
  message: string
  file?: string
}

export interface AssemblyPreview {
  preview_revision: string
  valid: boolean
  files: Record<string, string>
  defaults_used: string[]
  warnings: string[]
  pending_confirmations: string[]
  smoke: Record<string, unknown>
  issues: GenerationIssue[]
  rewrite: { replaced_files: string[]; reference: 'included' | 'unavailable' } | null
  session_revision: number
  saved: false
}

export interface GenerationApplyResult {
  status: 'completed'
  saved: true
  runtime_applied: false
  requires_restart: boolean
  pending_revision: string | null
  changed_files: string[] | boolean
  preview_revision: string
  source_revision: string
  notebook_version: string
  defaults_used: string[]
  operation_id: string
  replayed: boolean
  unchanged: boolean
}

interface InProgress {
  status: 'in_progress'
  operation_id: string
  retry_after_ms?: number
}

export interface GenerationImageInput {
  media_type: 'image/png' | 'image/jpeg' | 'image/webp'
  /** base64，不带 data: 前缀 */
  data: string
}

export interface GenerationCreateInput {
  source_kind: GenerationSourceKind
  text?: string
  keywords?: string[]
  image?: GenerationImageInput
}

/** 契约上限：起点文字 5000 字、关键词 20 个、每个 50 字，图片 5 MB */
export const SOURCE_TEXT_MAX = 5000
export const KEYWORDS_MAX = 20
export const KEYWORD_LENGTH_MAX = 50
export const IMAGE_MAX_BYTES = 5 * 1024 * 1024
export const IMAGE_ACCEPT = '.png,.jpg,.jpeg,.webp'
const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp'] as const

/** 图片读成 base64（不带 data: 前缀），创建会话与外貌步骤共用 */
export function readImageBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result).replace(/^data:[^,]*,/, ''))
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(file)
  })
}

/** 读成契约要的 {media_type, data}。类型不在白名单时返回 null，由调用方提示，不发给服务端 */
export async function imageInputFrom(file: File): Promise<GenerationImageInput | null> {
  const type = IMAGE_TYPES.find(item => item === file.type)
  if (!type) return null
  return { media_type: type, data: await readImageBase64(file) }
}
/** D5：每步保留的未采纳候选数 */
export const CANDIDATE_KEEP = 3

const MIN_RETRY_MS = 500
const base = (roleId: string) => `/v1/roles/${encodeURIComponent(roleId)}/generation`

export function newOperationId(): string {
  return crypto.randomUUID()
}

/** 某步的未采纳候选，新的在前，最多 3 个；后端没给 candidates 时退回单个 candidate */
export function candidatesOf(step: GenerationStepView): GenerationCandidate[] {
  const list = step.candidates ?? (step.candidate ? [step.candidate] : [])
  return list.slice(0, CANDIDATE_KEEP)
}

function wait(ms: number, signal?: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason ?? new DOMException('Aborted', 'AbortError'))
    const timer = setTimeout(resolve, ms)
    signal?.addEventListener('abort', () => {
      clearTimeout(timer)
      reject(signal.reason ?? new DOMException('Aborted', 'AbortError'))
    }, { once: true })
  })
}

/** 202 in_progress 时用同一个请求重发（同 operation_id），直到终态；总时长交给调用方的 AbortSignal */
async function untilDone<T>(send: () => Promise<Envelope<T | InProgress>>, signal?: AbortSignal): Promise<T> {
  for (;;) {
    const data = unwrap(await send())
    if (!data || (data as InProgress).status !== 'in_progress') return data as T
    await wait(Math.max(MIN_RETRY_MS, (data as InProgress).retry_after_ms || 0), signal)
  }
}

class RoleGenerationService {
  async get(roleId: string, signal?: AbortSignal): Promise<GenerationSession> {
    return unwrap(await apiClient.get<Envelope<GenerationSession>>(base(roleId), { signal }))
  }

  async create(roleId: string, input: GenerationCreateInput, operationId = newOperationId()): Promise<GenerationSession> {
    return unwrap(await apiClient.post<Envelope<GenerationSession>>(base(roleId), { operation_id: operationId, ...input }))
  }

  async discard(roleId: string, operationId = newOperationId()): Promise<void> {
    unwrap(await apiClient.delete<Envelope<unknown>>(base(roleId), { params: { operation_id: operationId } }))
  }

  /** 生成或重抽候选，一次模型调用；depends_on 必须是 GET 里的 required_depends_on */
  generate(
    roleId: string,
    step: GenerationStepName,
    request: {
      operation_id: string
      depends_on: Partial<Record<GenerationStepName, number>>
      instruction?: string
      replaces_candidate_id?: string
      /** D7（K9）：只有 appearance 可带，只用于这一次生成，不改会话 source */
      image?: GenerationImageInput
      /**
       * D11（K12）：编辑区里还没采纳的内容，格式同 content；只用于这一次生成，不保存。
       * 后端宽松校验：缺字段可以，未知字段或超出长度上限 422 GENERATION_CANDIDATE_INVALID（issues 的 field 以 `draft.` 开头）
       */
      draft?: GenerationContent
    },
    signal?: AbortSignal
  ): Promise<GenerationCandidate> {
    return untilDone(
      () => apiClient.post<Envelope<GenerationCandidate | InProgress>>(`${base(roleId)}/steps/${step}/generate`, request, { signal, timeout: 120000 }),
      signal
    )
  }

  /** 采纳：带 candidate_id 采纳候选（可附改过的 content）；不带 candidate_id 就是用户自己写的 content */
  async accept(
    roleId: string,
    step: GenerationStepName,
    request: { operation_id: string; expected_revision: number; candidate_id?: string; content?: GenerationContent }
  ): Promise<GenerationAcceptResult> {
    return unwrap(await apiClient.post<Envelope<GenerationAcceptResult>>(`${base(roleId)}/steps/${step}/accept`, request))
  }

  /** 对 stale 步骤显式确认「保持原样」 */
  async keep(roleId: string, step: GenerationStepName, request: { operation_id: string; expected_revision: number }): Promise<GenerationSession> {
    return unwrap(await apiClient.post<Envelope<GenerationSession>>(`${base(roleId)}/steps/${step}/keep`, request))
  }

  async assemble(roleId: string): Promise<AssemblyPreview> {
    return unwrap(await apiClient.post<Envelope<AssemblyPreview>>(`${base(roleId)}/assemble`, { scheduling_flags: {} }, { timeout: 120000 }))
  }

  apply(roleId: string, request: { operation_id: string; preview_revision: string }, signal?: AbortSignal): Promise<GenerationApplyResult> {
    return untilDone(
      () => apiClient.post<Envelope<GenerationApplyResult | InProgress>>(`${base(roleId)}/apply`, { ...request, scheduling_flags: {} }, { signal, timeout: 120000 }),
      signal
    )
  }
}

export const roleGenerationService = new RoleGenerationService()

/** 错误 details.issues 里合法的条目；格式不对的丢掉，不猜 */
export function generationIssuesOf(details: Record<string, unknown> | undefined): GenerationIssue[] {
  const raw = details?.issues
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is GenerationIssue =>
    Boolean(item) && typeof item === 'object'
    && typeof item.step === 'string' && typeof item.code === 'string' && typeof item.message === 'string'
  ).map(item => ({ ...item, field: typeof item.field === 'string' ? item.field : '$' }))
}
