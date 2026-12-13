/**
 * 微信渠道（v1.1 G4）的 API。契约：docs/N8-WECHATAUTO-CONTRACT.md（`codex/backend-v11-contracts` 第三稿，
 * 第二稿 11-15 验收，第三稿按 V1.1-PLAN §4.2 修订 D1 / D3 / D4）。
 * 响应形状对齐后端实现 `codex/v11-k5-wechat`（eb2af2e）的 backend/app/api/v1/routes/channels.py 与
 * backend/app/wechat_channel.py（public_settings、discover、conversations、ChannelWizard.view、retry_reply）。
 *
 * - 渠道设置全局一份；account_ref / conversation_ref 只能用同一 sidecar discovery 给出的脱敏标识
 * - 指引状态在后端按 wizard_id 持久化，当前步骤由已保存的事实推出，刷新后从同一步继续
 * - D1：primary_users: [] 表示明确跳过「这就是我」；D3：回复失败按 failure_id 重试；D4：换账号或文案升级要重新确认风险
 * - 指引全程不主动发消息；诊断用的测试发送不在指引主流程里
 */

import { apiClient } from './client'
import { Envelope, unwrap } from './response'
import type { JobAccepted } from './system'

export type ChannelStatus =
  | 'disconnected'
  | 'checking'
  | 'awaiting_login'
  | 'awaiting_account'
  | 'awaiting_allowlist'
  | 'awaiting_primary_user'
  | 'starting'
  | 'connected'
  | 'degraded'
  | 'stopping'
  | 'failed'

export type ConversationKind = 'private' | 'group'

/** D16：关系等级，与 Core RelationshipTier 同序（低 → 高） */
export const RELATIONSHIP_TIERS = ['stranger', 'acquaintance', 'close', 'romantic_interest', 'confirmed_romance'] as const
export type RelationshipTier = (typeof RELATIONSHIP_TIERS)[number]
/** D16：旧数据没有 primary_user_min_tier 时视为 close */
export const DEFAULT_MIN_TIER: RelationshipTier = 'close'

/** D16（K20）：Core 各档位的主动消息策略（来自 Core tier_policy）；旧 Core 给空对象 */
export interface TierPolicy {
  /** 每天名义上最多主动找几次 */
  nominal_quota: number
  /** 有特别想分享的事时破例的上限 */
  hard_cap: number
  /** 用户不说话多久之后才会主动找 */
  min_silence_seconds: number
}

export interface ChannelAccount {
  configured: boolean
  label: string | null
  last4: string | null
  account_ref?: string | null
}

export interface AllowlistEntry {
  conversation_ref: string
  kind: ConversationKind
  label: string
}

export interface RiskAck {
  version: string
  acknowledged_at: string
  account_ref: string
}

/** 高级设置（§4.3「待重启」各项），默认值沿用 Core 现值 */
export interface ChannelAdvanced {
  interval_seconds: number
  turn_quiet_seconds: number
  turn_active_seconds: number
  turn_continuation_seconds: number
  turn_max_seconds: number
  memory_extraction_enabled: boolean
  proactive_interval_seconds: number
  proactive_cooldown_seconds: number
  proactive_silence_seconds: number
  proactive_role_daily_hard_cap: number
  quiet_start_minute: number
  quiet_end_minute: number
  /** D26 §7：对话自然收尾，默认开（Q18）；K39 之前的后端没有这一项 */
  natural_end_enabled?: boolean
  /** D26 §7：G5 阈值与收尾记录过期时间（小时），G33 不提供输入 */
  natural_end_gap_hours?: number
  /** D26 §7：道别、去忙后的主动消息冷却（小时），G33 不提供输入 */
  natural_end_busy_cooldown_hours?: number
}

export interface ChannelSettings {
  enabled: boolean
  mode: 'desktop-local' | 'desktop-full'
  account: ChannelAccount
  allowlist: AllowlistEntry[]
  primary_user: { conversation_ref: string; label: string | null } | null
  primary_users?: string[]
  /** D1：用户明确跳过了「这就是我」；之后选了主用户即为 false */
  primary_user_skipped: boolean
  /** D16：「这就是我」的最低关系等级；改动立即生效，不需要重启 */
  primary_user_min_tier?: RelationshipTier
  relationship_tier_policies?: Partial<Record<RelationshipTier, TierPolicy>>
  proactive_enabled?: boolean
  proactive_targets?: string[]
  advanced?: ChannelAdvanced
  /** D4：确认时的文案版本与账号；换账号后为 null */
  risk_ack?: RiskAck | null
  pending_restart: boolean
  status: ChannelStatus
  reason_code?: string | null
  /** K30：保持熔断时的核对项（foreign_input、enter_unconfirmed 等）；诊断发送造成的熔断为 null */
  send_hold_reason?: string | null
  /** K42：同 ChannelStatusView.identity_step */
  identity_step?: IdentityStep | string | null
  last_error: { code: string } | null
  bridge_revision?: string
}

export interface ChannelSettingsPatch {
  enabled?: boolean
  account_ref?: string
  allowlist?: AllowlistEntry[]
  /** 空数组 = 明确跳过（D1） */
  primary_users?: string[]
  primary_user_min_tier?: RelationshipTier
  proactive_enabled?: boolean
  proactive_targets?: string[]
  advanced?: Partial<ChannelAdvanced>
}

export interface AccountCandidate {
  account_ref: string
  label: string
  last4: string
}

export interface DiscoverResult {
  client_version: string
  logged_in: boolean
  account_candidates: AccountCandidate[]
  /** 候选不止一个时必须由用户选，不能自动选第一个 */
  selection_required: boolean
  uia_available: boolean
  database_key_available: boolean
  bridge_revision: string
}

export interface ConversationCandidate {
  conversation_ref: string
  label: string
  kind: ConversationKind
  last_active_at: string | null
}

export interface ChannelCapabilities {
  mode: 'desktop-local' | 'desktop-full'
  scope_id?: string
  management?: boolean
  channels: boolean
  background_model_tasks?: boolean
  proactive?: boolean
  channel_kinds?: string[]
  channel_status?: string
}

export interface ChannelStatusView {
  status: ChannelStatus
  reason_code: string | null
  /**
   * K30（N8 K29 节修订）：保持熔断时的核对项，如 `foreign_input`（输入框里有不是她要发的文字，30 秒后复查还在）、
   * `enter_unconfirmed`；诊断发送造成的熔断为 null。旧后端没有这个字段
   */
  send_hold_reason?: string | null
  /**
   * K42（N8 文末 K42 节）：只在 reason_code = WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE 时有值，最近一次读登录账号停在哪一步；
   * 只是步骤名，不含 wxid、地址、路径。其余情况为 null
   */
  identity_step?: IdentityStep | string | null
  capabilities: ChannelCapabilities
  bridge_revision?: string
}

/** K29：「我已核对，继续发送」的返回——status 视图加 resumed */
export interface SendResumeResult extends ChannelStatusView {
  resumed: boolean
}

/** G27：发送暂停（熔断）——渠道降级且原因是结果不明 */
/**
 * K36（N8 文末）：电脑上登录的微信不是选定的账号。渠道停在 awaiting_account，不监听、不发送。
 * K54 起风险确认保留、后端每 10 秒重读，换回选定账号后自动恢复；也可以重新选择账号（会作废风险确认）。
 */
export function isAccountMismatch(view: { status?: string | null; reason_code?: string | null } | null | undefined): boolean {
  return view?.status === 'awaiting_account' && view.reason_code === 'WECHAT_ACCOUNT_MISMATCH'
}

/** K42（N8 文末 K42 节）：`identity_step` 的取值，与诊断 `wechat_account_identity_probe` 的 detail.step 相同 */
export const IDENTITY_STEPS = [
  'process_list',
  'import_bridge',
  'module_not_found',
  'open_process',
  'image_read',
  'landmark_not_found',
  'pointer_invalid',
  'wxid_invalid',
  // K68：看微信打开的文件，列得出来但没有任何账号目录里的文件（停在登录界面）
  'no_account_open'
] as const
export type IdentityStep = (typeof IDENTITY_STEPS)[number]

/**
 * K42（N8 文末 K42 节）：读不到电脑上登录的微信账号。渠道停在 awaiting_account，不监听、不发送、风险确认保留；
 * 每 10 秒重读，读到选定账号就自动启动，不用点「重启渠道」。
 */
export function isAccountIdentityUnavailable(view: { status?: string | null; reason_code?: string | null } | null | undefined): boolean {
  return view?.status === 'awaiting_account' && view.reason_code === 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE'
}

export function isSendPaused(view: { status?: string | null; reason_code?: string | null } | null | undefined): boolean {
  return view?.status === 'degraded' && view.reason_code === 'WECHAT_SEND_UNCONFIRMED'
}

/** G28：暂停是因为输入框里有别人的文字（K30「不碰，30 秒后复查」），还是结果不明（K29） */
export type SendPauseCause = 'foreign_input' | 'unconfirmed'

export function sendPauseCause(view: { send_hold_reason?: string | null } | null | undefined): SendPauseCause {
  return view?.send_hold_reason === 'foreign_input' ? 'foreign_input' : 'unconfirmed'
}

export interface RiskText {
  text_version: string
  paragraphs: string[]
}

export const WIZARD_STEPS = [
  'prepare',
  'discover',
  'account',
  'allowlist',
  'primary_user',
  'risk_ack',
  'activate',
  'first_message'
] as const

export type WizardStep = (typeof WIZARD_STEPS)[number] | 'completed'

export interface WizardView {
  wizard_id: string
  step: WizardStep
  completed_steps: WizardStep[]
  error: { step: WizardStep; reason_code: string; retryable: boolean } | null
  /** 激活后才有：是否已收到入站、是否已读回确认回复、10 分钟期限 */
  first_message: { received: boolean; replied: boolean; deadline: string } | null
  risk_text_version: string
  status: ChannelStatus
  bridge_revision?: string
  created_at: string
  updated_at: string
}

export interface ReplyRetryResult {
  verified: boolean
  reply_id: string
  failure_id: string
  attempts: number
}

/** 每条失败回复最多重试 3 次（N8 §4.2 D3） */
export const REPLY_RETRY_LIMIT = 3

function wizardQuery(wizardId?: string | null) {
  return wizardId ? { params: { wizard_id: wizardId } } : undefined
}

class WechatChannelService {
  async getSettings(signal?: AbortSignal): Promise<ChannelSettings> {
    return unwrap(await apiClient.get<Envelope<ChannelSettings>>('/v1/channels/wechatauto/settings', { signal }))
  }

  /** 先落库、再返回 pending_restart=true；不会在本次请求里启动 listener */
  async patchSettings(patch: ChannelSettingsPatch, wizardId?: string | null): Promise<ChannelSettings> {
    return unwrap(await apiClient.patch<Envelope<ChannelSettings>>('/v1/channels/wechatauto/settings', patch, wizardQuery(wizardId)))
  }

  /** 只检查本机微信进程、版本、登录账号候选与桥接能力；不发消息、不改微信 */
  async discover(wizardId?: string | null): Promise<DiscoverResult> {
    return unwrap(await apiClient.post<Envelope<DiscoverResult>>('/v1/channels/wechatauto/discover', {}, wizardQuery(wizardId)))
  }

  async conversations(accountRef: string, wizardId?: string | null): Promise<ConversationCandidate[]> {
    const data = unwrap(await apiClient.post<Envelope<{ items: ConversationCandidate[] }>>(
      '/v1/channels/wechatauto/discover/conversations', { account_ref: accountRef }, wizardQuery(wizardId)
    ))
    return data.items
  }

  /** 应用已保存配置并启动 desktop-full listener；202 + job_id，同一任务重复提交返回同一个 job */
  async restart(): Promise<JobAccepted & { reused?: boolean }> {
    return unwrap(await apiClient.post<Envelope<JobAccepted & { reused?: boolean }>>('/v1/channels/wechatauto/restart', {}))
  }

  async status(signal?: AbortSignal): Promise<ChannelStatusView> {
    return unwrap(await apiClient.get<Envelope<ChannelStatusView>>('/v1/channels/wechatauto/status', { signal }))
  }

  /**
   * G27 / K29（N8 文末 K29 节，Q15 = B）：自动核对后仍保持熔断时，用户在电脑上看过微信后手动解除
   * （后端重开发送器、调桥接 clear_unknown_send）。无请求体；不重发那一条，没发出的那段由「需要处理的回复」重发。
   * 没有熔断时 resumed=false 且什么都不改；渠道没在 desktop-full 运行或核对还在进行时 503 CHANNEL_CAPABILITY_DEGRADED。
   */
  async resumeSending(): Promise<SendResumeResult> {
    return unwrap(await apiClient.post<Envelope<SendResumeResult>>('/v1/channels/wechatauto/sends/resume'))
  }

  /**
   * G38 / K54（N8 文末 K54 节）：账号不符或读不到账号时立刻重读一次登录的微信账号，返回同 `status()` 的视图。
   * 读到选定账号时等启动走完再返回（风险确认保留）；正在检测或渠道不在等账号时不读，原样返回当前视图。无请求体
   */
  async recheckAccount(): Promise<ChannelStatusView> {
    return unwrap(await apiClient.post<Envelope<ChannelStatusView>>('/v1/channels/wechatauto/account/recheck'))
  }

  /** §8 风险说明原文与版本，启用前原样显示 */
  async riskText(signal?: AbortSignal): Promise<RiskText> {
    return unwrap(await apiClient.get<Envelope<RiskText>>('/v1/channels/wechatauto/risk', { signal }))
  }

  async createWizard(): Promise<WizardView> {
    return unwrap(await apiClient.post<Envelope<WizardView>>('/v1/channels/wechatauto/wizard', {}))
  }

  async getWizard(wizardId: string, signal?: AbortSignal): Promise<WizardView> {
    return unwrap(await apiClient.get<Envelope<WizardView>>(`/v1/channels/wechatauto/wizard/${encodeURIComponent(wizardId)}`, { signal }))
  }

  async acknowledgeRisk(wizardId: string, textVersion: string): Promise<WizardView> {
    return unwrap(await apiClient.post<Envelope<WizardView>>(
      `/v1/channels/wechatauto/wizard/${encodeURIComponent(wizardId)}/risk-ack`, { text_version: textVersion }
    ))
  }

  /** 保存 enabled 并启动重启任务；不发送任何消息 */
  async activate(wizardId: string): Promise<JobAccepted & { reused?: boolean }> {
    return unwrap(await apiClient.post<Envelope<JobAccepted & { reused?: boolean }>>(
      `/v1/channels/wechatauto/wizard/${encodeURIComponent(wizardId)}/activate`, {}
    ))
  }

  /** 第一条消息超时后重新开始等待（不影响已启用的渠道） */
  async restartFirstMessage(wizardId: string): Promise<WizardView> {
    return unwrap(await apiClient.post<Envelope<WizardView>>(
      `/v1/channels/wechatauto/wizard/${encodeURIComponent(wizardId)}/first-message/retry`, {}
    ))
  }

  /** D3：原样重发本进程内确定没发出去的那一条，不重新调用模型；成功后事件流会发 wechat.reply_sent（retried:true） */
  async retryReply(failureId: string): Promise<ReplyRetryResult> {
    return unwrap(await apiClient.post<Envelope<ReplyRetryResult>>(
      `/v1/channels/wechatauto/replies/${encodeURIComponent(failureId)}/retry`, {}
    ))
  }
}

export const wechatChannelService = new WechatChannelService()
