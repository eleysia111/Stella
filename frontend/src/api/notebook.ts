/**
 * 角色笔记本（F-V4）的 API。契约：docs/V1-B4-ROLE-NOTEBOOK-CONTRACT.md 第二稿（用户 11-13 验收）。
 *
 * - 章节标题、引导问题、修补码白名单都来自 GET 下发的 chapter_definitions，前端不另写一套
 * - 保存只存笔记；「应用到角色」才转换运行文件。两种版本（notebook_version、source_revision）随每个变更请求带上
 * - 应用可能返回 202 in_progress：用同一个请求（同 operation_id）稍后重发，直到终态
 * - AI 候选与反向整理都只是候选，saved:false；采纳后由用户保存
 */

import { apiClient } from './client'
import { Envelope, unwrap } from './response'
import { streamAiCompletion, type AiCandidate } from '@/utils/aiStream'

export const NOTEBOOK_CHAPTERS = [
  'identity',
  'personality_history',
  'speaking_style',
  'home_world',
  'customs_festivals',
  'daily_life',
  'relationships'
] as const

export type ChapterId = (typeof NOTEBOOK_CHAPTERS)[number]
export type NotebookChapters = Record<ChapterId, string>

export interface ChapterQuestion {
  id: string
  text: string
}

export interface TimeTerm {
  term: string
  slot_id: string | null
  start: string
  end: string
  issue_code: string | null
}

export interface TimeSupport {
  version: string
  timezone_name: string
  lunar_supported: boolean
  relative_dates_supported: boolean
  terms: TimeTerm[]
}

export interface ChapterDefinition {
  id: ChapterId
  title: string
  required: boolean
  questions: ChapterQuestion[]
  prompt_version: string
  allowed_issue_codes: string[]
  time_support?: TimeSupport
}

export interface LastApplication {
  applied_at: string
  operation_id: string
  provider_id: string | null
  model: string | null
  imported_history?: boolean
}

export interface NotebookView {
  exists: boolean
  notebook_version: string
  source_revision: string
  out_of_sync: boolean
  unapplied_changes: boolean
  chapters: NotebookChapters
  chapter_definitions: ChapterDefinition[]
  last_application: LastApplication | null
}

export interface NotebookSaveResult extends NotebookView {
  saved: true
  runtime_files_changed: false
  unchanged?: boolean
}

export interface NotebookVersions {
  notebook_version: string
  source_revision: string
}

/** 章级问题：chapter_id 为 null 表示找不到可靠归属的包级问题（契约 §6） */
export interface ChapterIssue {
  chapter_id: ChapterId | null
  code: string
  message: string
  missing_fields: string[]
}

export interface ApplyResult {
  status: 'completed'
  saved: true
  runtime_applied: boolean
  notebook_version: string
  source_revision: string
  pending_revision: string | null
  requires_restart: boolean
  changed_files: string[]
  converted_chapters: ChapterId[]
  preserved_chapters: ChapterId[]
  defaults_used: ChapterId[]
  operation_id: string
  replayed: boolean
  unchanged: boolean
}

interface ApplyInProgress {
  status: 'in_progress'
  operation_id: string
  replayed: boolean
  retry_after_ms: number
}

export interface ReverseCandidate {
  candidate_chapters: NotebookChapters
  candidate_token: string
  expires_at: string
  source_revision: string
  notebook_version: string
  provider_id: string
  model: string
}

export type NotebookAiMode = 'polish' | 'expand' | 'answer_questions' | 'fix_issues'

export interface NotebookAiRequest extends NotebookVersions {
  role_id: string
  /** ai-complete 的既有必填参数，笔记本 target 也要带；用角色显示名 */
  role_name: string
  chapter: ChapterId
  mode: NotebookAiMode
  existing_text: string
  instruction?: string
  answers?: { question_id: string; answer: string }[]
  issue_codes?: string[]
}

export interface NotebookAiCandidate extends AiCandidate {
  chapter_id: ChapterId
  mode: NotebookAiMode
  issue_codes: string[]
  notebook_version: string
  source_revision: string
  prompt_version: string
}

/** 契约上限：每章 20,000 字符，合计 100,000；AI 回答每项 5,000 */
export const CHAPTER_MAX = 20000
export const NOTEBOOK_MAX = 100000
export const ANSWER_MAX = 5000

/** 应用的轮询间隔有下限，避免后端给 0 时空转；总时长交给调用方的 AbortSignal */
const MIN_RETRY_MS = 500

const notebookPath = (roleId: string) => `/v1/roles/${encodeURIComponent(roleId)}/notebook`

export function emptyChapters(): NotebookChapters {
  return Object.fromEntries(NOTEBOOK_CHAPTERS.map(id => [id, ''])) as NotebookChapters
}

/** 前端生成 operation_id；浏览器与 WebView2 都有 crypto.randomUUID */
export function newOperationId(): string {
  return crypto.randomUUID()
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

class NotebookService {
  async get(roleId: string, signal?: AbortSignal): Promise<NotebookView> {
    return unwrap(await apiClient.get<Envelope<NotebookView>>(notebookPath(roleId), { signal }))
  }

  async save(roleId: string, versions: NotebookVersions, chapters: NotebookChapters): Promise<NotebookSaveResult> {
    return unwrap(await apiClient.put<Envelope<NotebookSaveResult>>(notebookPath(roleId), { ...versions, chapters }))
  }

  async reverse(roleId: string, versions: NotebookVersions): Promise<ReverseCandidate> {
    return unwrap(await apiClient.post<Envelope<ReverseCandidate>>(`${notebookPath(roleId)}/reverse`, versions))
  }

  async acceptReverse(roleId: string, token: string, versions: NotebookVersions, chapters: NotebookChapters): Promise<NotebookSaveResult> {
    return unwrap(await apiClient.post<Envelope<NotebookSaveResult>>(`${notebookPath(roleId)}/accept-reverse`, {
      candidate_token: token, ...versions, chapters
    }))
  }

  /**
   * 应用到角色。202 in_progress 时按 retry_after_ms 等待后用**同一个请求**重发（契约 §4）；
   * 网络错误也应由调用方用同一个 operationId 重试，确定终态后才换新 ID。
   */
  async apply(
    roleId: string,
    request: NotebookVersions & { operation_id: string; clear_chapter_ids: ChapterId[] },
    options: { signal?: AbortSignal; onProgress?: () => void } = {}
  ): Promise<ApplyResult> {
    for (;;) {
      const data = unwrap(await apiClient.post<Envelope<ApplyResult | ApplyInProgress>>(`${notebookPath(roleId)}/apply`, request, { signal: options.signal }))
      if (data.status !== 'in_progress') return data
      options.onProgress?.()
      await wait(Math.max(MIN_RETRY_MS, data.retry_after_ms || 0), options.signal)
    }
  }

  /** 章节 AI 候选：与旧 targets 共用流式通道，target_field 为 notebook.<章节> */
  streamChapter(request: NotebookAiRequest, onDelta: (text: string) => void, signal?: AbortSignal): Promise<NotebookAiCandidate> {
    const { chapter, answers, issue_codes, instruction, ...rest } = request
    return streamAiCompletion({
      url: apiClient.url('/v1/roles/studio/ai-complete'),
      headers: apiClient.authHeaders(),
      body: {
        ...rest,
        target_field: `notebook.${chapter}`,
        ...(instruction ? { instruction } : {}),
        ...(request.mode === 'answer_questions' ? { answers } : {}),
        ...(request.mode === 'fix_issues' ? { issue_codes } : {})
      },
      onDelta,
      signal
    }) as Promise<NotebookAiCandidate>
  }
}

export const notebookService = new NotebookService()

/** 错误 details.issues 里合法的章级问题；格式不对的条目丢掉，不猜 */
export function chapterIssuesOf(details: Record<string, unknown> | undefined): ChapterIssue[] {
  const raw = details?.issues
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is ChapterIssue =>
    Boolean(item) && typeof item === 'object'
    && (item.chapter_id === null || NOTEBOOK_CHAPTERS.includes(item.chapter_id))
    && typeof item.code === 'string' && typeof item.message === 'string'
  ).map(item => ({ ...item, missing_fields: Array.isArray(item.missing_fields) ? item.missing_fields : [] }))
}

/** 本章可以交给「让 AI 补齐」的问题码：只取服务端白名单里的（AVATAR_REQUIRED、SOURCE_SECTION_UNMAPPABLE 不在其中） */
export function fixableCodes(issues: ChapterIssue[], definition: ChapterDefinition | undefined): string[] {
  if (!definition) return []
  const allowed = new Set(definition.allowed_issue_codes)
  return [...new Set(issues.map(item => item.code).filter(code => allowed.has(code)))].slice(0, 8)
}
