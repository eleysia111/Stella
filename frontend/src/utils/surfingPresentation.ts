import type {
  BilibiliLoginPollState, BilibiliLoginState, BilibiliPauseReason, ThoughtSource, ThoughtStatus, ThoughtWatched, VideoInputTest
} from '@/api/surfing'
import type { StellaStatus } from '@/components/ui/shared'
import { formatProjectDateTime } from '@/utils/time'

/** 扫码前、登录区固定显示的风险提示（D27 §6.6，原文照抄，后端不返回文案） */
export const BILIBILI_RISK_TEXT =
  'B 站对自动化访问有风控，可能限制账号。建议用小号登录；凭证只存在这台电脑上，用 Windows DPAPI 加密，随时可以退出并删除。'

/** 退出登录后的说明（D27 §6.3）：不调用 B 站的退出接口，这次登录在 B 站那边要等它自己过期 */
export const BILIBILI_LOGOUT_TEXT = '如需立刻作废，可以在 B 站 App 的登录设备管理里移除这台电脑'

/**
 * 关注分区的可选项：B 站主分区编号（后端 ranking 按 `rid` 取排行，§6.1）。
 * 后端不给分区名，这张表是前端内置的；只放主分区，番剧、电影这类走另一套排行的分区不放。
 * 已保存但不在表里的编号显示成「分区 N」，不丢。
 */
export const BILIBILI_ZONES: readonly { value: number; label: string }[] = [
  { value: 1, label: '动画' },
  { value: 3, label: '音乐' },
  { value: 129, label: '舞蹈' },
  { value: 4, label: '游戏' },
  { value: 36, label: '知识' },
  { value: 188, label: '科技' },
  { value: 234, label: '运动' },
  { value: 223, label: '汽车' },
  { value: 160, label: '生活' },
  { value: 211, label: '美食' },
  { value: 217, label: '动物圈' },
  { value: 119, label: '鬼畜' },
  { value: 155, label: '时尚' },
  { value: 5, label: '娱乐' },
  { value: 181, label: '影视' }
]

export function zoneLabel(zone: number): string {
  return BILIBILI_ZONES.find(item => item.value === zone)?.label ?? `分区 ${zone}`
}

export interface UidParseResult {
  uids: string[]
  /** 认不出来的片段，原样列出来让用户改 */
  invalid: string[]
}

/**
 * 关注的 UP 主：每行（或逗号、空格分隔）一个，可以是纯数字 UID，也可以是空间链接 `space.bilibili.com/<UID>`。
 * 前端取出数字再提交（接口只收 1–20 位数字字符串）；重复的只留一个。
 */
export function parseUpUids(text: string): UidParseResult {
  const uids: string[] = []
  const invalid: string[] = []
  for (const raw of text.split(/[\s,，、]+/)) {
    const piece = raw.trim()
    if (!piece) continue
    const link = /^(?:https?:\/\/)?(?:m\.)?space\.bilibili\.com\/(\d{1,20})(?:[/?#].*)?$/i.exec(piece)
    const uid = link?.[1] ?? (/^\d{1,20}$/.test(piece) ? piece : null)
    if (uid === null) invalid.push(piece)
    else if (!uids.includes(uid)) uids.push(uid)
  }
  return { uids, invalid }
}

const at = (value: string | null | undefined) => {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
}

export const LOGIN_STATE_TEXT: Readonly<Record<BilibiliLoginState, string>> = {
  anonymous: '没有登录（匿名看热门）',
  logged_in: '已登录',
  expired: '登录已失效，已退回匿名'
}

export function loginStateText(state: BilibiliLoginState | string, loggedInAt: string | null): string {
  const base = LOGIN_STATE_TEXT[state as BilibiliLoginState] ?? '登录状态未知'
  const when = state === 'logged_in' ? at(loggedInAt) : null
  return when ? `${base}（${when} 扫码）` : base
}

export const PAUSE_REASON_TEXT: Readonly<Record<BilibiliPauseReason, string>> = {
  risk_control: 'B 站触发了风控',
  consecutive_failures: '连续 3 次请求失败',
  sign_failed: 'B 站的请求签名对不上，可能是规则变了'
}

/** 停用说明：「B 站来源暂停到 12/10 18:30：B 站触发了风控。到时间会自动恢复」；没停用返回 null */
export function pauseText(pausedUntil: string | null, reason: BilibiliPauseReason | string | null): string | null {
  if (!pausedUntil && !reason) return null
  const why = reason ? PAUSE_REASON_TEXT[reason as BilibiliPauseReason] ?? '出现了没登记的问题' : '原因未记录'
  const until = at(pausedUntil)
  return `${until ? `B 站来源暂停到 ${until}` : 'B 站来源已暂停'}：${why}。到时间会自动恢复，不用做什么。`
}

export const POLL_STATE_TEXT: Readonly<Record<BilibiliLoginPollState, string>> = {
  waiting: '用 B 站 App 扫一扫这个二维码',
  scanned: '已扫码，请在手机上确认登录',
  logged_in: '登录成功',
  expired: '二维码过期了，重新生成一个再扫'
}

/** 扫码登录起不来时的说明（503 BILIBILI_UNAVAILABLE 的 reason_code，§6.3） */
export function loginUnavailableText(reasonCode: unknown, retryAt: unknown): string {
  const when = typeof retryAt === 'string' ? at(retryAt) : null
  if (reasonCode === 'BUDGET_EXHAUSTED') return `B 站这一小时的请求次数用完了，请在 ${when ?? '下一个整点'} 之后再扫码`
  if (reasonCode === 'PAUSED') return `B 站来源停用中，请在 ${when ?? '停用结束'} 之后再扫码`
  return 'B 站连不上，或者返回了看不懂的内容。过一会儿再试'
}

export const THOUGHT_STATUS_TEXT: Readonly<Record<ThoughtStatus, string>> = {
  pending: '还没分享',
  shared: '分享过',
  expired: '已过期'
}

export const THOUGHT_SOURCE_TEXT: Readonly<Record<ThoughtSource, string>> = {
  user_shared: '别人发给她的',
  bilibili: '她在 B 站看到的'
}

export function thoughtSourceText(source: string): string {
  return THOUGHT_SOURCE_TEXT[source as ThoughtSource] ?? '其他来源'
}

/** 一条念头的时间行：「12/10 09:12 读到 · 12/17 09:12 过期」，分享过的加「分享给 2 个人」 */
export function thoughtMetaText(thought: { created_at: string; expires_at: string; status: ThoughtStatus | string; shared_count: number }): string {
  const parts: string[] = []
  const created = at(thought.created_at)
  if (created) parts.push(`${created} 读到`)
  if (thought.shared_count > 0) parts.push(`分享给 ${thought.shared_count} 个人`)
  const expires = at(thought.expires_at)
  if (expires) parts.push(thought.status === 'expired' ? `${expires} 过期了` : `${expires} 过期`)
  return parts.join(' · ')
}

// ---------------------------------------------------------------- v1.3 看视频（D28）

/** D28 §5：念头是怎么「看」出来的 */
export const THOUGHT_WATCHED_TEXT: Readonly<Record<ThoughtWatched, string>> = {
  native: '看了视频和声音',
  frames: '看了画面',
  text_only: '只看了文字'
}

/** 没有 watched（普通链接、旧数据）返回 null，不显示；未登记的值显示「看法未知」 */
export function thoughtWatchedText(watched: string | null | undefined): string | null {
  if (!watched) return null
  return THOUGHT_WATCHED_TEXT[watched as ThoughtWatched] ?? '看法未知'
}

/** D28 §4.2 判定的 reason（video_input_test 诊断事件同一组值） */
export const VIDEO_TEST_REASON_TEXT: Readonly<Record<string, string>> = {
  wrong_order: '颜色的先后顺序答错了',
  rejected: '供应商不收视频，或者说不支持这种内容',
  truncated: '回答被截断了，没说完三种颜色',
  no_answer: '回答里没有说全三种颜色',
  http_error: '供应商返回了错误，或者连不上',
  timeout: '等了 60 秒没有回答',
  decoder_missing: '这台电脑上找不到看视频用的 ffmpeg，可能是安装包不完整'
}

export interface VideoTestSummary {
  status: StellaStatus | null
  title: string
  detail: string
  /** 能不能打开原生视频 */
  ready: boolean
}

const seconds = (ms: number | null | undefined) => (typeof ms === 'number' && ms >= 0 ? `${Math.max(1, Math.round(ms / 1000))} 秒` : null)

/** 视频输入测试的一句结论和说明 */
export function videoTestSummary(test: VideoInputTest | null): VideoTestSummary {
  if (!test || test.status === 'untested') {
    return { status: null, title: '还没测过', detail: '测一次，看当前用的对话模型能不能看视频。测试只发一段本机生成的 3 秒彩色视频，不碰 B 站。', ready: false }
  }
  const who = [test.model, at(test.tested_at ?? null) ? `${at(test.tested_at ?? null)} 测的` : null, seconds(test.elapsed_ms) ? `用了 ${seconds(test.elapsed_ms)}` : null]
    .filter(Boolean).join('，')
  const reason = test.reason ? VIDEO_TEST_REASON_TEXT[test.reason] ?? `原因：${test.reason}` : ''
  if (test.status === 'passed' && test.valid !== false) {
    return { status: 'success', title: '能看视频', detail: who ? `${who}。可以打开原生视频。` : '可以打开原生视频。', ready: true }
  }
  if (test.status === 'passed') {
    return { status: 'warning', title: '结果已经不适用', detail: '换过对话供应商或模型，原来的测试结果不再算数。重新测一次。', ready: false }
  }
  if (test.status === 'failed') {
    return { status: 'error', title: '这个模型看不了视频', detail: [reason, who].filter(Boolean).join('。') + '。故事板（画面拼图）照常可用。', ready: false }
  }
  if (test.status === 'inconclusive') {
    return { status: 'warning', title: '没测出结果', detail: [reason, '可以再测一次'].filter(Boolean).join('，') + '。', ready: false }
  }
  return { status: null, title: '测试结果看不懂', detail: '重新测一次。', ready: false }
}

/** 429 VIDEO_INPUT_TEST_TOO_SOON 的说明 */
export function videoTestTooSoonText(retryAt: unknown): string {
  const when = typeof retryAt === 'string' ? at(retryAt) : null
  return when ? `两次测试至少隔一分钟，${when} 之后可以再测` : '两次测试至少隔一分钟，稍后再测'
}

/** 原生视频开关下面的一句说明 */
export function nativeVideoHint(source: { native_video: boolean; watch_frames: boolean }, testReady: boolean): string {
  if (!source.watch_frames) return '「看视频的画面」关着时不下载视频，原生视频也不用。'
  // 开着但测试失效时，页面用单独的提醒框说明（Surfing.vue），这里只给常规说明，免得重复
  if (!source.native_video && !testReady) return '要先在下面通过一次「视频输入测试」才能打开。'
  return '只用于她自己刷 B 站：5 分钟以内的视频连声音一起交给模型看，更花 token（一次约 2–5 万输入 token）。微信里的链接一律用故事板。'
}
