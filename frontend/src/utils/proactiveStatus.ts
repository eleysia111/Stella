import type { ProactiveStatus } from '@/api/world'
import { tierLabel } from './relationshipTier'
import { formatProjectDate, formatProjectDateTime } from './time'

/**
 * G21（D18）：伴侣主页「主动消息」一行的文案。原因码来自 Core 调度器与主动轮询（K23 的 proactive_decision），
 * 未登记的原样显示。{name} 换成伴侣名字。
 */
export const PROACTIVE_REASON_TEXT: Readonly<Record<string, string>> = {
  // 调度器：推迟（defer）
  awaiting_silence: '你刚说过话，{name}会等一会儿再主动找你',
  quiet_hours: '现在是夜间免打扰时段',
  cooldown: '刚主动发过一条，正在冷却',
  unanswered_backoff: '前几条主动消息你还没回，{name}会隔久一点再找你',
  retry_backoff: '上次没发出去，稍后再试',
  failure_circuit_open: '连续几次没发出去，先暂停一阵',
  // K41：模型限流（429），等冷却结束再试，不算发送失败
  model_rate_limited: '模型那边暂时限流，等一会儿再试',
  // D26 §5：这段聊天刚自然收尾（道了晚安、说了再见、对方去忙），冷却结束前不主动找
  natural_end_hold: '刚聊完收了个尾，{name}过一阵再主动找你',
  // 调度器：跳过（suppress）
  daily_quota_exhausted: '今天的配额用完了',
  daily_hard_cap: '今天已经到上限了，特别想分享的事也不再破例',
  role_daily_hard_cap: '{name}今天主动发的消息已经到「每天主动消息上限」',
  carrier_not_allowed_for_tier: '按现在的关系，{name}还不会因为这类事主动找你',
  duplicate_event: '这件事已经跟你说过了',
  candidate_resolved: '这件事已经聊过了',
  expired_event: '想说的事已经过时了',
  disabled: '主动消息没有打开',
  invalid_relationship_tier: '关系等级读不出来',
  // 主动轮询：生成与发送前
  inbound_during_generation: '正想着要说什么时你发来了消息，改为直接回你',
  model_no_send: '{name}想了想，这次决定不发',
  proactive_pre_send_blocked: '发送前的检查没通过，这次不发',
  repeated_recent_advice: '和最近说过的话太像，这次不发',
  candidate_gone: '想说的事已经不在了',
  provider_unavailable: '对话模型暂时用不了',
  proactive_generation_skipped: '这次没有写出要发的话',
  // K31：发送失败（action=failed），不计入今天已发，候选留到下一轮
  text_send_failed: '写好了，但正文没能发出去，不算今天已发，下一轮再试'
}

/** 发送时 reason 是候选类型码：为什么找你 */
export const PROACTIVE_SENT_TEXT: Readonly<Record<string, string>> = {
  share_event: '想跟你分享一件事',
  memory: '想起了以前的事',
  emotion: '心情有起伏，想跟你说说',
  companionship: '想陪陪你',
  scheduled_time: '到了说好的时间',
  silence: '好一阵没聊了',
  followup: '接着之前的话题',
  manual: '手动触发',
  sent: '发了一条'
}

const DAILY_REASONS: ReadonlySet<string> = new Set(['daily_quota_exhausted', 'daily_hard_cap', 'role_daily_hard_cap'])

const fill = (text: string, name: string) => text.replace(/\{name\}/g, name || '伴侣')

export function proactiveReasonText(reason: string, name: string): string {
  const text = PROACTIVE_REASON_TEXT[reason]
  return text ? fill(text, name) : reason
}

function clock(value: string | null | undefined, now: Date): string | null {
  if (!value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  const sameDay = formatProjectDate(date) === formatProjectDate(now)
  const time = formatProjectDateTime(date, { hour: '2-digit', minute: '2-digit', hour12: false })
  if (sameDay) return `今天 ${time}`
  return formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
}

export interface ProactiveView {
  /** ok = 在发；waiting = 在发但最近一次没发；off = 没在发（渠道或开关）；unknown = 读不出 */
  tone: 'ok' | 'waiting' | 'off' | 'unknown'
  /** 主句 */
  headline: string
  /** 关系等级与来源 */
  tier: string | null
  /** 最近一次决定 */
  detail: string | null
  /** 下一次可能发送的时间 */
  next: string | null
  /** 没在发时给去渠道页的入口 */
  fix: boolean
}

/**
 * @param status world-state 的 proactive_status；undefined = 后端还没交付（不显示），null = 读不出
 * @param channelRunning world-state 的 channel_running，用来区分「渠道没运行」和「没打开主动消息」
 */
export function describeProactive(
  status: ProactiveStatus | null,
  { name, channelRunning, now = new Date() }: { name: string; channelRunning?: boolean; now?: Date }
): ProactiveView {
  if (!status) return { tone: 'unknown', headline: '暂时读不出主动消息的状态', tier: null, detail: null, next: null, fix: false }
  if (!status.enabled) {
    const headline = channelRunning === false || channelRunning === undefined
      ? '主动消息只在微信渠道运行时才会发，现在渠道没在运行'
      : fill('微信渠道在运行，但没有打开主动消息，{name}不会先找你', name)
    return { tone: 'off', headline, tier: null, detail: null, next: null, fix: true }
  }
  if (!status.tier) {
    return { tone: 'off', headline: '还没有主动消息的对象：在微信渠道指定「这就是我」后才会发', tier: null, detail: null, next: null, fix: true }
  }
  const tier = `关系：${tierLabel(status.tier)}${status.tier_source === 'minimum' ? '（你设的最低关系）' : status.tier_source === 'earned' ? '（聊出来的）' : ''}`
  const headline = `今天已发 ${status.sent_today} 条 / 配额 ${status.quota_today} 条`
  const last = status.last_decision
  if (!last) return { tone: 'ok', headline, tier, detail: '今天还没有做过决定', next: null, fix: false }
  const at = clock(last.at, now)
  if (last.action === 'sent') {
    const why = PROACTIVE_SENT_TEXT[last.reason] ?? last.reason
    return { tone: 'ok', headline, tier, detail: `${at ? `${at} ` : ''}主动发了一条：${why}`, next: null, fix: false }
  }
  // 跳过（suppress）通常不给 next_at；按天计数的几种原因说明明天重新计数
  const next = clock(last.next_at, now) ?? (DAILY_REASONS.has(last.reason) ? '明天重新计数' : null)
  return {
    tone: 'waiting',
    headline,
    tier,
    detail: `${at ? `${at} ` : ''}${last.action === 'failed' ? '没发出去' : '没发'}：${proactiveReasonText(last.reason, name)}`,
    next: next ? (last.next_at ? `下一次最早 ${next}` : `下一次：${next}`) : null,
    fix: false
  }
}
