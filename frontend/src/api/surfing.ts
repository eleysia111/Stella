/**
 * 冲浪与念头池（契约 docs/D27-SURFING-CONTRACT.md §5、§6，K49–K51 后端 a0bccba）。
 *
 * - 设置按角色存：`/v1/roles/{role_id}/surfing`；B 站账号和停用状态是整台机器一个，每个角色读到的都一样
 * - 扫码登录路径不带 role_id（§6.3）：生成二维码、每 2 秒查一次、退出登录删除本机凭证
 * - 前端只显示 `sources` 里出现的来源；只读字段（login_state 等）PATCH 里不发
 * - v1.3 看视频（D28 §4.2、§5、§6、§10.3）：`watch_frames` 只管看不看画面，微信里的视频链接也只看它；
 *   原生视频要当前对话供应商通过「视频输入测试」（整台电脑一份）
 */
import { apiClient } from './client'
import { Envelope, unwrap } from './response'

export type BilibiliLoginState = 'anonymous' | 'logged_in' | 'expired'
export type BilibiliPauseReason = 'risk_control' | 'consecutive_failures' | 'sign_failed'
export type ThoughtStatus = 'pending' | 'shared' | 'expired'
export type ThoughtSource = 'user_shared' | 'bilibili'
/** D28 §5：她是怎么「看」的；普通链接和 v1.3 之前的记录为 null */
export type ThoughtWatched = 'native' | 'frames' | 'text_only'

/** D28 §11.7（K69）：看视频的高级设置，微信里收到的视频和自己刷共用 */
export interface VideoWatchSettings {
  /** 下载画质上限：360 / 480 / 720 */
  max_height: 360 | 480 | 720
  /** 一次「看」最多下载多少 MB，12–200；原生视频另外 20 MB 封顶 */
  max_download_mb: number
  /** 取视频的时间窗口（秒），30–600；到点一帧都没有就说网卡 */
  fetch_seconds: number
  /** 只看前几分钟，1–60 */
  max_minutes: number
  /** 故事板帧数：0 = 自动（8 / 12），或 4–16 */
  frame_count: number
  /** 模型写感想的单次超时（秒），60–600，超时再试一次 */
  model_timeout_seconds: number
}

export const VIDEO_WATCH_DEFAULTS: Readonly<VideoWatchSettings> = {
  max_height: 360, max_download_mb: 48, fetch_seconds: 120, max_minutes: 10, frame_count: 0, model_timeout_seconds: 240
}

/** 与后端 `app/surfing.py` 的 WATCH_RANGES 一致 */
export const VIDEO_WATCH_LIMITS = {
  heights: [360, 480, 720] as const,
  downloadMb: [12, 200], fetchSeconds: [30, 600], maxMinutes: [1, 60], frameCount: [4, 16], modelSeconds: [60, 600]
} as const

export interface BilibiliSource {
  enabled: boolean
  /** B 站分区编号，0–5 个；空数组表示全站热门 */
  zones: number[]
  /** UP 主 UID（数字字符串），0–20 个 */
  up_uids: string[]
  /** 每天最多「看」几个，1–10 */
  daily_read_limit: number
  login_state: BilibiliLoginState
  logged_in_at: string | null
  paused_until: string | null
  pause_reason: BilibiliPauseReason | null
  /** D28 §10.3：下载视频看画面；微信里收到视频链接时看不看也只看这一项（不看总开关、不看登录） */
  watch_frames: boolean
  /** D28 §4.2：原生视频模式（只用于自己刷）；当前供应商没有有效的「通过」测试时改成 true 会 422 */
  native_video: boolean
  /** 原生视频每天最多几次，0–10 */
  native_video_daily_limit: number
  /** 只读：开关开着且测试结果对当前供应商仍有效 */
  native_video_ready: boolean
  /** D28 §11.7；旧后端没有这个字段时按默认值显示 */
  watch?: VideoWatchSettings
}

export interface SurfingSettings {
  enabled: boolean
  /** 0–5，0 表示只进念头池、不主动分享 */
  daily_share_limit: number
  sources: {
    user_shared?: { enabled: boolean }
    bilibili?: BilibiliSource
  }
  thought_counts: Record<ThoughtStatus, number>
}

export interface SurfingPatch {
  enabled?: boolean
  daily_share_limit?: number
  sources?: {
    user_shared?: { enabled: boolean }
    bilibili?: Partial<Pick<BilibiliSource, 'enabled' | 'zones' | 'up_uids' | 'daily_read_limit' | 'watch_frames' | 'native_video' | 'native_video_daily_limit'>> & {
      /** 部分更新：只改传了的键 */
      watch?: Partial<VideoWatchSettings>
    }
  }
}

export interface Thought {
  thought_id: string
  source: ThoughtSource | string
  title: string
  /** 她第一人称的一句想法 */
  thought: string
  /** 清洗后的网址 */
  url: string
  status: ThoughtStatus
  shared_count: number
  created_at: string
  expires_at: string
  /** D28 §5；可能没有这个字段（旧数据） */
  watched?: ThoughtWatched | string | null
}

export type VideoInputTestStatus = 'passed' | 'failed' | 'inconclusive' | 'untested'

/** D28 §4.2「视频输入测试」：整台电脑一份；没测过时只有 status = untested */
export interface VideoInputTest {
  status: VideoInputTestStatus | string
  /** 这条结果是否仍适用于当前对话供应商和模型 */
  valid?: boolean
  provider_id?: string | null
  model?: string | null
  tested_at?: string | null
  elapsed_ms?: number | null
  usage?: { prompt_tokens: number | null; completion_tokens: number | null }
  reason?: string | null
}

export interface BilibiliLoginStart {
  login_id: string
  /** PNG data URL，直接给 <img> */
  qr_image: string
  expires_at: string
}

export type BilibiliLoginPollState = 'waiting' | 'scanned' | 'logged_in' | 'expired'

/** 契约上限（D27 §5、§6.2） */
export const SURFING_LIMITS = {
  dailyShareMax: 5,
  dailyReadMin: 1,
  dailyReadMax: 10,
  nativeDailyMax: 10,
  zones: 5,
  upUids: 20,
  thoughts: 100
} as const

const roleBase = (roleId: string) => `/v1/roles/${encodeURIComponent(roleId)}/surfing`
const LOGIN = '/v1/surfing/bilibili/login'
const VIDEO_TEST = '/v1/surfing/video-input-test'

export const surfingService = {
  async get(roleId: string, signal?: AbortSignal): Promise<SurfingSettings> {
    return unwrap(await apiClient.get<Envelope<SurfingSettings>>(roleBase(roleId), { signal }))
  },

  /** 422 SURFING_SETTINGS_INVALID（details.field 指出哪个字段）；返回同 GET */
  async update(roleId: string, patch: SurfingPatch): Promise<SurfingSettings> {
    return unwrap(await apiClient.patch<Envelope<SurfingSettings>>(roleBase(roleId), patch))
  },

  async thoughts(roleId: string, query: { status?: ThoughtStatus | null; limit?: number } = {}, signal?: AbortSignal): Promise<Thought[]> {
    const params: Record<string, string> = {}
    if (query.status) params.status = query.status
    if (query.limit) params.limit = String(query.limit)
    const data = unwrap(await apiClient.get<Envelope<{ items: Thought[] }>>(`${roleBase(roleId)}/thoughts`, { params, signal }))
    return data.items
  },

  /** 409 BILIBILI_LOGIN_IN_PROGRESS；503 BILIBILI_UNAVAILABLE（details.reason_code、retry_at） */
  async startLogin(): Promise<BilibiliLoginStart> {
    return unwrap(await apiClient.post<Envelope<BilibiliLoginStart>>(LOGIN))
  },

  /** 404 BILIBILI_LOGIN_NOT_FOUND：二维码不存在或已丢弃，按过期处理 */
  async pollLogin(loginId: string, signal?: AbortSignal): Promise<BilibiliLoginPollState> {
    const data = unwrap(await apiClient.get<Envelope<{ state: BilibiliLoginPollState }>>(`${LOGIN}/${encodeURIComponent(loginId)}`, { signal }))
    return data.state
  },

  async videoInputTest(signal?: AbortSignal): Promise<VideoInputTest> {
    return unwrap(await apiClient.get<Envelope<VideoInputTest>>(VIDEO_TEST, { signal }))
  },

  /**
   * 同步做一次测试（最长约 60 秒）。409 VIDEO_INPUT_TEST_RUNNING；429 VIDEO_INPUT_TEST_TOO_SOON（details.retry_at）。
   * 不调 B 站，用当前对话供应商发一个本机生成的 3 秒视频。
   */
  async runVideoInputTest(): Promise<VideoInputTest> {
    return unwrap(await apiClient.post<Envelope<VideoInputTest>>(VIDEO_TEST, undefined, { timeout: 90_000 }))
  },

  /** 204：删除本机凭证，login_state 变 anonymous */
  async logout(): Promise<void> {
    await apiClient.delete(LOGIN)
  }
}
