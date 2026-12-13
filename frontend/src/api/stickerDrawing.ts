/**
 * 画表情包（契约 docs/N12-STICKER-DRAWING-CONTRACT.md，v1.1.4 G19b–G19d）。
 *
 * - 形象卡、画一张、伴侣现画都属于某个角色，路径都在 /v1/roles/{role_id}/… 下（N2 隔离）
 * - 提示词只在服务端拼，这里不发任何提示词；参考图和生成的图只经文件接口取成 object URL 显示
 * - 每次画图都会调用生图供应商、产生费用：页面在发请求前写明
 */
import { apiClient } from './client'
import { Envelope, unwrap } from './response'
import { fetchApiBlob } from './transport'
import type { Sticker, StickerEmotion, StickerScene } from './stickers'

export type StickerStyleStatus = 'empty' | 'draft' | 'ready'
export type StickerReferenceSource = 'user' | 'ai_turnaround'

export interface StickerReference {
  file: string
  source: StickerReferenceSource
}

export interface StickerStyle {
  schema_version: number
  status: StickerStyleStatus
  style_description: string
  appearance_points: string
  references: StickerReference[]
  confirmed_at: string | null
}

/** AI 补全的候选：只给预览，不保存；token 10 分钟有效 */
export interface StyleCompletion {
  style_description: string
  appearance_points: string
  turnaround_token: string
}

export interface StyleConfirm {
  style_description: string
  appearance_points: string
  turnaround_token?: string
}

/**
 * D20（N12 第三稿）：用户自己写「想画什么」，服务端套固定外框 `n12-sticker-v2`（同一个角色、单人表情包构图、
 * 透明底、配字规则），用户的话只进外框的「画面内容」一栏。情绪和场景可以不填，入库时自动打标签（Q14）。
 */
export interface DrawRequest {
  prompt: string
  caption?: string
  emotion?: StickerEmotion
  scene?: StickerScene
}

export interface DrawResult {
  draw_token: string
  preview_url: string
  /** K19c：上游没给透明底、本地去白底也失败时为 false，预览是原图 */
  background_removed?: boolean
}

export type DrawingUnavailableReason = 'style_not_ready' | 'no_image_provider' | 'edits_unsupported'

export interface CompanionDrawing {
  enabled: boolean
  daily_limit: number
  drawn_today: number
  available: boolean
  unavailable_reason: DrawingUnavailableReason | null
}

export interface BlockedIntent {
  emotion: StickerEmotion
  scene: StickerScene
  blocked_at: string
}

/** N12 §3：参考图 1–4 张，PNG / JPEG / WebP，单张 ≤ 5 MB；描述与要点各 ≤ 300 字 */
export const STYLE_LIMITS = {
  references: 4,
  referenceBytes: 5 * 1024 * 1024,
  referenceAccept: '.png,.jpg,.jpeg,.webp',
  text: 300
} as const

/** N12 §4：配字最多 8 个字 */
export const CAPTION_MAX = 8
/** D20：「想画什么」1–500 字 */
export const PROMPT_MAX = 500
/** N12 §5：每日上限 1–10，默认 3 */
export const DAILY_LIMIT_RANGE = [1, 10] as const
/** D23：手动画和 AI 补全的服务端总时限 180 秒；客户端等 200 秒再放弃 */
export const DRAW_TIMEOUT_MS = 200_000
/** D21：AI 润色走对话模型，和生成链的单步一样等 120 秒 */
export const POLISH_TIMEOUT_MS = 120_000
/** 等太久的失败：上游超时、网关超时、客户端等满 200 秒 */
export const DRAW_TIMEOUT_CODES: ReadonlySet<string> = new Set(['UPSTREAM_TIMEOUT', 'GATEWAY_TIMEOUT', 'ECONNABORTED'])

const role = (roleId: string) => `/v1/roles/${encodeURIComponent(roleId)}`
const style = (roleId: string) => `${role(roleId)}/sticker-style`
const drawing = (roleId: string) => `${role(roleId)}/sticker-drawing`

export const stickerDrawingService = {
  // ---------------------------------------------------------------- 形象卡（§3）

  async getStyle(roleId: string, signal?: AbortSignal): Promise<StickerStyle> {
    return unwrap(await apiClient.get<Envelope<StickerStyle>>(style(roleId), { signal }))
  },

  async uploadReference(roleId: string, file: File): Promise<StickerStyle> {
    const form = new FormData()
    form.append('file', file, file.name)
    // 同 roles.importPackage：必须显式声明 multipart，否则 axios 会把 FormData 转成 JSON
    return unwrap(await apiClient.post<Envelope<StickerStyle>>(`${style(roleId)}/references`, form, {
      headers: { 'Content-Type': 'multipart/form-data' }
    }))
  },

  /** 「从形象里挑一张」：不默认用立绘，只在用户点了才用（§2.2 第 1 条） */
  async referenceFromAsset(roleId: string, asset: 'illustration' | 'avatar'): Promise<StickerStyle> {
    return unwrap(await apiClient.post<Envelope<StickerStyle>>(`${style(roleId)}/references`, { from_asset: asset }))
  },

  async deleteReference(roleId: string, file: string): Promise<StickerStyle> {
    return unwrap(await apiClient.delete<Envelope<StickerStyle>>(`${style(roleId)}/references/${encodeURIComponent(file)}`))
  },

  /**
   * 参考图预览。N12 §3 只列了读形象卡的 JSON，没有读单张参考图的接口；
   * 前端按这个路径开发，契约补充记在 docs/V1.1.4-TASKS.md §3。
   */
  async referenceImage(roleId: string, file: string, signal?: AbortSignal): Promise<Blob> {
    return (await fetchApiBlob(`${style(roleId)}/references/${encodeURIComponent(file)}`, { signal })).blob
  },

  /** AI 补全：只有一张参考图时可用；先看图写描述，再画一张三视图。不保存 */
  async complete(roleId: string, signal?: AbortSignal): Promise<StyleCompletion> {
    return unwrap(await apiClient.post<Envelope<StyleCompletion>>(`${style(roleId)}/complete`, undefined, { signal, timeout: DRAW_TIMEOUT_MS }))
  },

  async completionImage(roleId: string, token: string, signal?: AbortSignal): Promise<Blob> {
    return (await fetchApiBlob(`${style(roleId)}/complete/${encodeURIComponent(token)}/image`, { signal })).blob
  },

  async confirm(roleId: string, body: StyleConfirm): Promise<StickerStyle> {
    return unwrap(await apiClient.put<Envelope<StickerStyle>>(style(roleId), body))
  },

  // ---------------------------------------------------------------- 画一张（§4）

  async draw(roleId: string, body: DrawRequest, signal?: AbortSignal): Promise<DrawResult> {
    return unwrap(await apiClient.post<Envelope<DrawResult>>(`${role(roleId)}/stickers/draw`, body, { signal, timeout: DRAW_TIMEOUT_MS }))
  },

  /** D21：用对话模型把「想画什么」改写成具体的画面描述（≤ 300 字），结合形象卡和人设摘要。不保存；prompt 可以为空 */
  async polishPrompt(roleId: string, prompt: string, signal?: AbortSignal): Promise<string> {
    return unwrap(await apiClient.post<Envelope<{ prompt: string }>>(`${role(roleId)}/stickers/prompt-polish`, { prompt }, { signal, timeout: POLISH_TIMEOUT_MS })).prompt
  },

  async drawImage(roleId: string, token: string, signal?: AbortSignal): Promise<Blob> {
    return (await fetchApiBlob(`${role(roleId)}/stickers/draw/${encodeURIComponent(token)}/image`, { signal })).blob
  },

  async saveDraw(roleId: string, token: string): Promise<Sticker> {
    return unwrap(await apiClient.post<Envelope<Sticker>>(`${role(roleId)}/stickers/draw/${encodeURIComponent(token)}/save`))
  },

  // ---------------------------------------------------------------- 伴侣现画（§5）

  async getDrawing(roleId: string, signal?: AbortSignal): Promise<CompanionDrawing> {
    return unwrap(await apiClient.get<Envelope<CompanionDrawing>>(drawing(roleId), { signal }))
  },

  async saveDrawing(roleId: string, body: Pick<CompanionDrawing, 'enabled' | 'daily_limit'>): Promise<CompanionDrawing> {
    return unwrap(await apiClient.put<Envelope<CompanionDrawing>>(drawing(roleId), body))
  },

  async listBlocked(roleId: string, signal?: AbortSignal): Promise<BlockedIntent[]> {
    return unwrap(await apiClient.get<Envelope<{ items: BlockedIntent[] }>>(`${drawing(roleId)}/blocked`, { signal })).items
  },

  async unblock(roleId: string, emotion: StickerEmotion, scene: StickerScene): Promise<void> {
    await apiClient.delete(`${drawing(roleId)}/blocked/${encodeURIComponent(emotion)}/${encodeURIComponent(scene)}`)
  }
}

// ---------------------------------------------------------------- 文案

export const STYLE_STATUS_TEXT: Readonly<Record<StickerStyleStatus, string>> = {
  empty: '还没有参考图',
  draft: '待你确认',
  ready: '已就绪'
}

/** 画不了的原因（§5 unavailable_reason，手动画同样适用），附带去哪里处理 */
export const UNAVAILABLE_TEXT: Readonly<Record<DrawingUnavailableReason, { text: string; action: string; to: string | null }>> = {
  style_not_ready: { text: '形象卡还没确认，先在上面上传参考图并确认。', action: '去形象卡', to: null },
  no_image_provider: { text: '还没有使用中的生图供应商。', action: '去添加生图供应商', to: '/providers' },
  edits_unsupported: { text: '使用中的生图模型不能带参考图，画不出同一个角色。换一个能带参考图的生图供应商后才能画。', action: '去供应商中心', to: '/providers' }
}

/** 配字长度按字算（和后端 8 个字一致，emoji 也算一个字） */
export const captionLength = (text: string) => [...text.trim()].length

/** 三视图在一张图里横排正、侧、背：预览按宽度三等分（N12 §3、实现要点） */
export const TURNAROUND_VIEWS = ['正面', '侧面', '背面'] as const
