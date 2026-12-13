/**
 * 表情库（契约 docs/N11-STICKER-LIBRARY-CONTRACT.md，K17 `b9e5073` / `380cfa7`）。
 *
 * - 表情只属于绑定的那个角色（§2.2 第 9 条）：所有路径都在 /v1/roles/{role_id}/stickers… 下，草稿角色也能用
 * - 情绪、场景是固定枚举，后端定英文，这里只管中文显示（§2.1）；加词走契约
 * - send_mode / collect_reason 由服务端推导，前端只显示，不自己判断能不能发
 * - 图片预览要带鉴权头，走 fetchApiBlob 取成 object URL，不直接把 URL 塞给 <img>
 */
import { apiClient } from './client'
import { Envelope, unwrap } from './response'
import { fetchApiBlob } from './transport'

export const STICKER_EMOTIONS = [
  'happy', 'shy', 'sad', 'angry', 'surprised', 'wronged', 'coquettish', 'sleepy', 'smug', 'speechless', 'love', 'comfort'
] as const
export const STICKER_SCENES = [
  'greeting', 'good_morning', 'good_night', 'thanks', 'apology', 'encourage', 'celebrate', 'meal', 'waiting_reply', 'praised', 'acting_cute'
] as const
export type StickerEmotion = (typeof STICKER_EMOTIONS)[number]
export type StickerScene = (typeof STICKER_SCENES)[number]

export const EMOTION_LABELS: Readonly<Record<StickerEmotion, string>> = {
  happy: '开心', shy: '害羞', sad: '难过', angry: '生气', surprised: '惊讶', wronged: '委屈',
  coquettish: '撒娇', sleepy: '困', smug: '得意', speechless: '无语', love: '爱你', comfort: '安慰'
}
/** 场景的「撒娇」是 acting_cute，与情绪的 coquettish 同名不同词表（N11 §12 第 4 条） */
export const SCENE_LABELS: Readonly<Record<StickerScene, string>> = {
  greeting: '打招呼', good_morning: '早安', good_night: '晚安', thanks: '道谢', apology: '道歉', encourage: '鼓励',
  celebrate: '庆祝', meal: '吃饭', waiting_reply: '等回复', praised: '被夸奖', acting_cute: '撒娇'
}

/** 契约 §2 的上限 */
export const STICKER_LIMITS = {
  files: 50,
  fileBytes: 32 * 1024 * 1024,
  labels: 3,
  tags: 8,
  tagLength: 12,
  name: 20,
  description: 80
} as const

export type StickerSendMode = 'sticker' | 'image' | 'image_disabled' | 'untagged' | 'collect_only'
export type StickerCollectReason = 'animated_webp' | 'animated_png' | 'animated_pixels_exceed_bridge_limit'
export type StickerSort = 'imported' | 'last_sent' | 'name'

export interface Sticker {
  slug: string
  name: string
  description: string
  emotions: StickerEmotion[]
  scenes: StickerScene[]
  tags: string[]
  format: 'gif' | 'png' | 'jpeg' | 'webp'
  animated: boolean
  frames: number
  width: number
  height: number
  bytes: number
  send_mode: StickerSendMode
  collect_reason: StickerCollectReason | null
  enabled: boolean
  /** 只对静态图有意义，默认 true；动图为 null */
  allow_image_send: boolean | null
  blocked_by_policy: boolean
  source: 'import' | 'ai_drawn'
  /** N12 §5（Q11）：AI 画的表情是谁画的；导入的为 null */
  trigger?: 'manual' | 'companion' | null
  imported_at: string
  last_sent_at: string | null
  sent_count: number
}

export interface SendCapability {
  channel: string | null
  client_version: string | null
  sticker_live_verified: boolean
  image_send_verified: boolean
  status: 'verified' | 'unverified' | 'no_channel'
}

export interface TaggingCapability {
  provider_id: string | null
  provider_name: string | null
  image_input: 'supported' | 'unsupported' | 'unknown'
}

export interface StickerCounts {
  total: number
  /** D30 §2：全部表情的字节数之和，导出对话框显示「约 X MB」 */
  total_bytes: number
  sticker: number
  image: number
  image_disabled: number
  untagged: number
  collect_only: number
}

export interface StickerLibrary {
  items: Sticker[]
  counts: StickerCounts
  send_capability: SendCapability
  tagging_capability: TaggingCapability
  import_preferences: { auto_tag: boolean }
}

export interface StickerQuery {
  emotion?: StickerEmotion | null
  scene?: StickerScene | null
  send_mode?: StickerSendMode | null
  enabled?: boolean | null
  /** N12 §5（Q11）：只看伴侣现画的 */
  trigger?: 'companion' | null
  sort?: StickerSort
}

export type ImportItemStatus = 'queued' | 'processing' | 'imported' | 'duplicate' | 'collect_only' | 'rejected' | 'cancelled'
export type TaggingResult = 'done' | 'skipped' | 'image_unsupported' | 'no_provider' | 'timeout' | 'failed'

export interface ImportItem {
  index: number
  filename?: string
  status: ImportItemStatus
  slug?: string
  send_mode?: StickerSendMode
  collect_reason?: StickerCollectReason
  reason_code?: string
  tagging?: TaggingResult
}

export interface ImportJob {
  job_id: string
  status: 'running' | 'done' | 'cancelled'
  total: number
  done: number
  items: ImportItem[]
}

export interface StickerPatch {
  name?: string
  description?: string
  emotions?: StickerEmotion[]
  scenes?: StickerScene[]
  tags?: string[]
  enabled?: boolean
  allow_image_send?: boolean
}

export interface StickerSuggestion {
  name: string
  description: string
  emotions: StickerEmotion[]
  scenes: StickerScene[]
  tags: string[]
}

/** v1.2 K46：批量删除的结果；missing 是库里已经没有的 slug（别处删掉了），不算失败 */
export interface BatchDeleteResult {
  deleted: string[]
  missing: string[]
}

/** v1.2 K46：批量打标签的目标，选中的几张，或全部待打标签的 */
export type BatchRetagTarget = { slugs: string[] } | { untagged: true }

/** K46（N11 §3）：批量打标签里每一张的状态。queued / processing 还没轮到或正在打，cancelled 是停止时没开始的 */
export type BatchTaggingState =
  | 'queued' | 'processing' | 'done' | 'timeout' | 'failed' | 'image_unsupported' | 'no_provider' | 'rate_limited' | 'missing' | 'cancelled'

/**
 * v1.2 K46：批量打标签任务。结果直接保存（Q25），名字也换成 AI 起的，用户手动改过的名字不覆盖。
 * `done` 是已处理张数（含失败），`failed` 是其中失败的；status 为 failed 表示任务意外中断。
 */
export interface BatchRetagJob {
  job_id: string
  status: 'running' | 'done' | 'cancelled' | 'failed'
  total: number
  done: number
  failed: number
  items: { slug: string; tagging: BatchTaggingState }[]
}

const base = (roleId: string) => `/v1/roles/${encodeURIComponent(roleId)}/stickers`

export const stickersService = {
  async list(roleId: string, query: StickerQuery = {}, signal?: AbortSignal): Promise<StickerLibrary> {
    const params: Record<string, string> = {}
    if (query.emotion) params.emotion = query.emotion
    if (query.scene) params.scene = query.scene
    if (query.send_mode) params.send_mode = query.send_mode
    if (typeof query.enabled === 'boolean') params.enabled = String(query.enabled)
    if (query.trigger) params.trigger = query.trigger
    if (query.sort && query.sort !== 'imported') params.sort = query.sort
    return unwrap(await apiClient.get<Envelope<StickerLibrary>>(base(roleId), { params, signal }))
  },

  /** 202 {job_id, total}；超过 50 个返回 422 STICKER_IMPORT_TOO_MANY（调用方先拦，这里不截断） */
  async importFiles(roleId: string, files: File[], autoTag: boolean): Promise<{ job_id: string; total: number }> {
    const form = new FormData()
    for (const file of files) form.append('files', file, file.name)
    form.append('auto_tag', autoTag ? 'true' : 'false')
    // 同 roles.importPackage：必须显式声明 multipart，否则 axios 会把 FormData 转成 JSON
    return unwrap(await apiClient.post<Envelope<{ job_id: string; total: number }>>(`${base(roleId)}/import`, form, {
      headers: { 'Content-Type': 'multipart/form-data' }
    }))
  },

  async importStatus(roleId: string, jobId: string, signal?: AbortSignal): Promise<ImportJob> {
    return unwrap(await apiClient.get<Envelope<ImportJob>>(`${base(roleId)}/import/${encodeURIComponent(jobId)}`, { signal }))
  },

  async cancelImport(roleId: string, jobId: string): Promise<ImportJob> {
    return unwrap(await apiClient.post<Envelope<ImportJob>>(`${base(roleId)}/import/${encodeURIComponent(jobId)}/cancel`))
  },

  async update(roleId: string, slug: string, patch: StickerPatch): Promise<Sticker> {
    return unwrap(await apiClient.patch<Envelope<Sticker>>(`${base(roleId)}/${encodeURIComponent(slug)}`, patch))
  },

  async remove(roleId: string, slug: string): Promise<void> {
    await apiClient.delete(`${base(roleId)}/${encodeURIComponent(slug)}`)
  },

  /** K46：1–200 张，调用方分批；与导入、批量打标签互斥（409 STICKER_JOB_BUSY） */
  async batchDelete(roleId: string, slugs: string[]): Promise<BatchDeleteResult> {
    return unwrap(await apiClient.post<Envelope<BatchDeleteResult>>(`${base(roleId)}/batch-delete`, { slugs }))
  },

  /**
   * K46：202 {job_id, total}；`{untagged: true}` 最多取 200 张。供应商不能看图整批 409 STICKER_TAGGING_UNAVAILABLE，
   * 没有供应商 503 NO_ACTIVE_PROVIDER，已有导入或批量任务 409 STICKER_JOB_BUSY
   */
  async batchRetag(roleId: string, target: BatchRetagTarget): Promise<{ job_id: string; total: number }> {
    return unwrap(await apiClient.post<Envelope<{ job_id: string; total: number }>>(`${base(roleId)}/batch-retag`, target))
  },

  async batchRetagStatus(roleId: string, jobId: string, signal?: AbortSignal): Promise<BatchRetagJob> {
    return unwrap(await apiClient.get<Envelope<BatchRetagJob>>(`${base(roleId)}/batch-retag/${encodeURIComponent(jobId)}`, { signal }))
  },

  /** 停止：已保存的保留，未开始的标 cancelled */
  async cancelBatchRetag(roleId: string, jobId: string): Promise<BatchRetagJob> {
    return unwrap(await apiClient.post<Envelope<BatchRetagJob>>(`${base(roleId)}/batch-retag/${encodeURIComponent(jobId)}/cancel`))
  },

  /** 只给建议，不保存；用户点保存才 PATCH */
  async retag(roleId: string, slug: string): Promise<StickerSuggestion> {
    const data = unwrap(await apiClient.post<Envelope<{ suggestion: StickerSuggestion }>>(`${base(roleId)}/${encodeURIComponent(slug)}/retag`))
    return data.suggestion
  },

  async file(roleId: string, slug: string, signal?: AbortSignal): Promise<Blob> {
    const fetched = await fetchApiBlob(`${base(roleId)}/${encodeURIComponent(slug)}/file`, { signal })
    return fetched.blob
  }
}

// ---------------------------------------------------------------- 展示

export const SEND_MODE_LABELS: Readonly<Record<StickerSendMode, string>> = {
  sticker: '以表情发出',
  image: '以图片发出',
  image_disabled: '不以图片发出',
  untagged: '待打标签',
  collect_only: '只能收藏'
}

export const COLLECT_REASON_TEXT: Readonly<Record<StickerCollectReason, string>> = {
  animated_webp: '动图 WebP，微信不能当表情发',
  animated_png: 'APNG 动图，微信只能把多帧 GIF 当表情发',
  animated_pixels_exceed_bridge_limit: '动图超过 1600 万像素，桥接发不出去'
}

export const REJECT_REASON_TEXT: Readonly<Record<string, string>> = {
  STICKER_FORMAT_UNSUPPORTED: '不是 GIF / PNG / JPEG / WebP 图片',
  STICKER_EMPTY: '文件是空的',
  STICKER_TOO_LARGE: '超过 32 MB',
  STICKER_DECODE_FAILED: '看起来是图片，但打不开',
  STICKER_PIXELS_TOO_MANY: '图片太大（超过 5000 万像素）'
}

export const TAGGING_TEXT: Readonly<Record<TaggingResult, string>> = {
  done: '已打标签',
  skipped: '没有自动打标签',
  image_unsupported: '供应商不能看图，需要手动打标签',
  no_provider: '没有使用中的供应商，需要手动打标签',
  timeout: '打标签超时，需要手动打标签',
  failed: '打标签失败，需要手动打标签'
}

/** 一张卡片的状态说明：「以表情发出」「只能收藏：动图 WebP，微信不能当表情发」 */
export function sendModeText(sticker: Pick<Sticker, 'send_mode' | 'collect_reason' | 'enabled'>): string {
  if (!sticker.enabled) return '已停用'
  if (sticker.send_mode === 'collect_only' && sticker.collect_reason) return `只能收藏：${COLLECT_REASON_TEXT[sticker.collect_reason] ?? sticker.collect_reason}`
  return SEND_MODE_LABELS[sticker.send_mode] ?? sticker.send_mode
}

/** 导入进度里一行的文案；未登记的原因码原样显示 */
export function importItemText(item: ImportItem): string {
  switch (item.status) {
    case 'queued': return '等待中'
    case 'processing': return '识别中'
    case 'imported': {
      const tagging = item.tagging && item.tagging !== 'done' ? `，${TAGGING_TEXT[item.tagging] ?? item.tagging}` : ''
      return `已入库 · ${SEND_MODE_LABELS[item.send_mode ?? 'sticker'] ?? item.send_mode}${tagging}`
    }
    case 'duplicate': return '重复，库里已经有这张'
    case 'collect_only': return `只能收藏：${item.collect_reason ? COLLECT_REASON_TEXT[item.collect_reason] ?? item.collect_reason : '桥接发不了'}`
    case 'rejected': return `被拒：${item.reason_code ? REJECT_REASON_TEXT[item.reason_code] ?? item.reason_code : '原因未知'}`
    case 'cancelled': return '已停止，没有导入'
    default: return item.status
  }
}

export interface ImportSummary {
  sendable: number
  sticker: number
  image: number
  untagged: number
  collectOnly: number
  duplicate: number
  rejected: number
  cancelled: number
}

/** 导入完成后的汇总：几张能发（其中几张是静态图，以图片发出）、几张待打标签、只能收藏、重复、被拒 */
export function summarizeImport(items: readonly ImportItem[]): ImportSummary {
  const summary: ImportSummary = { sendable: 0, sticker: 0, image: 0, untagged: 0, collectOnly: 0, duplicate: 0, rejected: 0, cancelled: 0 }
  for (const item of items) {
    if (item.status === 'imported') {
      if (item.send_mode === 'sticker') summary.sticker += 1
      else if (item.send_mode === 'image') summary.image += 1
      else if (item.send_mode === 'untagged') summary.untagged += 1
    } else if (item.status === 'collect_only') summary.collectOnly += 1
    else if (item.status === 'duplicate') summary.duplicate += 1
    else if (item.status === 'rejected') summary.rejected += 1
    else if (item.status === 'cancelled') summary.cancelled += 1
  }
  summary.sendable = summary.sticker + summary.image
  return summary
}

export function summaryText(summary: ImportSummary): string {
  const parts = [`${summary.sendable} 张能发${summary.image ? `（其中 ${summary.image} 张静态图以图片发出）` : ''}`]
  if (summary.untagged) parts.push(`${summary.untagged} 张待打标签`)
  if (summary.collectOnly) parts.push(`${summary.collectOnly} 张只能收藏`)
  if (summary.duplicate) parts.push(`${summary.duplicate} 张重复`)
  if (summary.rejected) parts.push(`${summary.rejected} 张被拒`)
  if (summary.cancelled) parts.push(`${summary.cancelled} 张没导入（已停止）`)
  return parts.join('，')
}

/** K46：批量删除、批量打标签一次最多 200 张 */
export const BATCH_LIMIT = 200

/** 批量打标签失败原因的短文案（结果汇总里用「超时 2 张」这种写法）；未登记的原样显示 */
export const BATCH_TAGGING_FAILURE_TEXT: Readonly<Partial<Record<BatchTaggingState, string>>> = {
  timeout: '超时',
  failed: '模型没给出能用的标签',
  image_unsupported: '供应商不能看图',
  no_provider: '没有使用中的供应商',
  rate_limited: '供应商限流',
  missing: '打之前被删掉了'
}

/** 还没打（排队、正在打、停止时没开始）的状态 */
const PENDING_TAGGING: ReadonlySet<BatchTaggingState> = new Set(['queued', 'processing', 'cancelled'])

export interface BatchRetagSummary {
  succeeded: number
  failed: number
  /** 停止或中断时没轮到的 */
  untouched: number
  /** 失败原因 → 张数，按张数从多到少 */
  reasons: { reason: string; count: number }[]
}

/** 批量打标签的汇总：按每项的 tagging 数 */
export function summarizeBatchRetag(job: Pick<BatchRetagJob, 'items'>): BatchRetagSummary {
  const reasons = new Map<string, number>()
  let succeeded = 0
  let untouched = 0
  for (const item of job.items) {
    if (item.tagging === 'done') succeeded += 1
    else if (PENDING_TAGGING.has(item.tagging)) untouched += 1
    else {
      const reason = BATCH_TAGGING_FAILURE_TEXT[item.tagging] ?? item.tagging
      reasons.set(reason, (reasons.get(reason) ?? 0) + 1)
    }
  }
  const sorted = [...reasons].map(([reason, count]) => ({ reason, count })).sort((a, b) => b.count - a.count)
  return { succeeded, failed: sorted.reduce((sum, entry) => sum + entry.count, 0), untouched, reasons: sorted }
}

export function batchRetagSummaryText(summary: BatchRetagSummary): string {
  const parts = [`${summary.succeeded} 张打好了标签`]
  if (summary.failed) parts.push(`${summary.failed} 张失败（${summary.reasons.map(entry => `${entry.reason} ${entry.count} 张`).join('，')}）`)
  if (summary.untouched) parts.push(`${summary.untouched} 张没处理`)
  return parts.join('，')
}

/** §2.2 第 4 条：超过 50 个整批不开始，不悄悄丢文件 */
export function batchProblem(count: number): string | null {
  if (count > STICKER_LIMITS.files) return `一次最多 ${STICKER_LIMITS.files} 个，这次拖了 ${count} 个。请分批导入。`
  return null
}

/** 自由标签：去空白、去重；返回问题文案或 null（契约 §2：最多 8 个，每个 1–12 字，不能有换行和控制字符） */
export function tagsProblem(tags: readonly string[]): string | null {
  if (tags.length > STICKER_LIMITS.tags) return `标签最多 ${STICKER_LIMITS.tags} 个`
  // eslint-disable-next-line no-control-regex
  if (tags.some(tag => !tag || [...tag].length > STICKER_LIMITS.tagLength || /[\u0000-\u001f\u007f]/.test(tag))) {
    return `每个标签 1–${STICKER_LIMITS.tagLength} 个字，不能换行`
  }
  return null
}

export function normalizeTags(text: string): string[] {
  return [...new Set(text.split(/[,，、\n]/).map(tag => tag.trim()).filter(Boolean))]
}
