/**
 * G29（v1.1.8 K35）：两个事件名本身说不清的运行日志，按 detail 换成能看懂的一句话。
 *
 * - `proactive_snapshot_skipped`（Core `stella/proactive/poller.py`）：`reason` 为 `disabled` / `quiet_hours` /
 *   `global_delivery_failure_circuit` / `snapshot_provider_failure_circuit`，后三种带 `retry_at`。
 *   事件名直译是「跳过读取主动消息状态」，但它真正说的是「这一轮主动消息为什么没跑、什么时候再试」
 * - `runtime_event_redacted`：不在白名单里的事件被整条隐藏；K35 起记忆提取失败等带安全的 `step`
 *
 * - D26（K39）自然收尾的三条审计：`reply_skipped_natural_end` / `reply_closure_linger` 带 `reason`，
 *   `reply_closure_overridden` 带 `from` / `to` / `guard`
 *
 * - K42（N8 文末 K42 节）`wechat_account_identity_probe`：读登录账号停在哪一步（`step`），不含 wxid、地址、路径
 *
 * 未登记的 reason / step 返回 null，调用方保持原来的事件名文案，不猜。
 */
import { formatProjectDate, formatProjectDateTime } from './time'

export const PROACTIVE_SKIP_TEXT: Readonly<Record<string, string>> = {
  disabled: '主动消息没有打开，这一轮不检查',
  quiet_hours: '现在是夜间免打扰时段，主动消息先停着',
  global_delivery_failure_circuit: '主动消息连续失败，暂停一会儿再试',
  snapshot_provider_failure_circuit: '连续几次读不出主动消息要用的状态，暂停一会儿再试'
}

/** K35：被隐藏的运行事件带上的 step；整句替换「已隐藏的运行事件」 */
export const REDACTED_STEP_TEXT: Readonly<Record<string, string>> = {
  memory_extraction: '记忆提取失败，稍后会重试'
}

/** D26 §2.1：收尾原因 */
export const CLOSURE_REASON_TEXT: Readonly<Record<string, string>> = {
  goodnight: '互道了晚安',
  goodbye: '互相道了别',
  busy: '对方说去忙了',
  sleep: '对方说去睡了',
  ack_after_linger: '已经收过尾，对方只回了附和'
}

/** D26 §3：校验器为什么改判；G2 只在 close 降成 linger 时出现 */
export const CLOSURE_GUARD_TEXT: Readonly<Record<string, string>> = {
  G1: '对方在提问',
  G2: '对方请她帮忙或叫了她',
  G3: '对方分享了新东西',
  G4: '对方在倾诉',
  G5: '离她上一次说话隔了很久，算新开的话题',
  G6: '「对话自然收尾」已关闭'
}

/** K42（N8 K42 节的表）：读电脑上登录的微信账号停在哪一步。横幅「详情」和诊断日志共用 */
export const IDENTITY_STEP_TEXT: Readonly<Record<string, string>> = {
  process_list: '没有找到正在运行的微信，可能还没打开',
  import_bridge: '微信桥接组件还没准备好',
  module_not_found: '微信还没完全启动（只找到了辅助进程）',
  open_process: '没有权限读取微信进程',
  image_read: '读不了微信的主程序',
  landmark_not_found: '这个版本的微信里找不到账号的位置，可能是微信更新了',
  pointer_invalid: '微信可能还没登录，或者版本有变化',
  wxid_invalid: '读到的账号格式不对，可能是微信版本有变化',
  no_account_open: '微信还没登录账号（停在登录界面），登录后会自动继续'
}

export function identityStepText(step: unknown): string | null {
  return typeof step === 'string' ? IDENTITY_STEP_TEXT[step] ?? null : null
}

function closureReason(detail: Record<string, unknown>): string | null {
  return typeof detail.reason === 'string' ? CLOSURE_REASON_TEXT[detail.reason] ?? null : null
}

/** D28 §8 / §11.5：video_watch_failed、video_followup_skipped 的 reason */
export const VIDEO_REASON_TEXT: Readonly<Record<string, string>> = {
  network_slow: '网太慢，取视频的时间用完了一帧都没下到',
  timeout: '超时',
  download_failed: '下载失败',
  decode_failed: '画面解不开',
  no_stream: '没有可用的视频流',
  too_large: '视频超过下载上限',
  not_visible: '稿件不可见',
  paused: 'B 站暂时停用',
  budget: '本小时的观看预算不足',
  disabled: '看画面开关已关闭',
  empty: '模型没写出内容',
  send_blocked: '发送被拦下',
  merged_into_next_turn: '并进了下一轮回复'
}

export const VIDEO_PHASE_TEXT: Readonly<Record<string, string>> = { fetch: '取视频', watch: '看视频' }

export const VIDEO_STEP_TEXT: Readonly<Record<string, string>> = {
  playurl: '拿到了视频地址',
  download: '视频下载好了',
  frames: '截好了画面',
  model: '写完了感想'
}

/** retry_at 写成「今天 17:02」或「12/2 08:00」；解析不了不写 */
function retryText(value: unknown, now: Date): string | null {
  if (typeof value !== 'string' || !value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  const time = formatProjectDateTime(date, { hour: '2-digit', minute: '2-digit', hour12: false })
  if (formatProjectDate(date) === formatProjectDate(now)) return `今天 ${time}`
  return formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
}

/**
 * 整句替换事件名文案；null 表示没有可替换的，沿用事件名的中文
 * @param now 只用来判断 retry_at 是不是今天
 */
export function logDetailMessage(event: string, detail: Record<string, unknown>, now: Date = new Date()): string | null {
  if (event === 'video_watch_skipped') {
    const reasons: Record<string, string> = {
      first_reply_not_sent: '第一句没有发出去', group_chat: '群聊只回第一句',
      paused: 'B 站暂时停用', budget: '本小时的观看预算不足',
      disabled: '看画面开关已关闭', decoder_missing: '解码器和进度条预览图都不可用'
    }
    const reason = reasons[String(detail.reason)]
    return reason ? `没有去看这个视频（${reason}）` : null
  }
  // D28 §11.5（K69）：分清是没下下来（取视频）还是看的时候出了问题
  if (event === 'video_watch_failed' || event === 'video_followup_skipped') {
    const reason = VIDEO_REASON_TEXT[String(detail.reason)]
    if (!reason) return null
    const phase = VIDEO_PHASE_TEXT[String(detail.phase)]
    const seconds = typeof detail.elapsed_ms === 'number' ? `，用了 ${Math.round(detail.elapsed_ms / 1000)} 秒` : ''
    const head = event === 'video_watch_failed' ? '没能看完一个视频' : '看完后没有接着说'
    return `${head}（${phase ? `${phase}时` : ''}${reason}${seconds}）`
  }
  if (event === 'video_watch_progress') {
    const step = VIDEO_STEP_TEXT[String(detail.step)]
    if (!step) return null
    const seconds = typeof detail.elapsed_ms === 'number' ? `，第 ${Math.round(detail.elapsed_ms / 1000)} 秒` : ''
    const size = typeof detail.bytes === 'number' ? `，${(detail.bytes / 1048576).toFixed(1)} MB` : ''
    const height = typeof detail.height === 'number' && detail.height ? `，${detail.height}p` : ''
    return `看视频：${step}${size}${height}${seconds}`
  }
  if (event === 'proactive_snapshot_skipped') {
    const reason = typeof detail.reason === 'string' ? PROACTIVE_SKIP_TEXT[detail.reason] : undefined
    if (!reason) return null
    const retry = retryText(detail.retry_at, now)
    return retry ? `${reason}（${retry} 再试）` : reason
  }
  // D26（K39）：自然收尾的三条审计；认不出的 reason / guard 不猜，沿用动作名
  if (event === 'reply_skipped_natural_end') {
    const reason = closureReason(detail)
    return reason ? `她觉得这段聊天自然结束了（${reason}），这条没有回` : null
  }
  if (event === 'reply_closure_linger') {
    const reason = closureReason(detail)
    return reason ? `她简短收了个尾（${reason}）` : null
  }
  if (event === 'reply_closure_overridden') {
    const guard = typeof detail.guard === 'string' ? CLOSURE_GUARD_TEXT[detail.guard] : undefined
    if (!guard) return null
    // G2「只叫了名字」：close 降成 linger，她仍回一句
    if (detail.to === 'linger') return `她想不回，但${guard}，改为简短回一句`
    return `她想收尾，但${guard}，照常回复了`
  }
  if (event === 'wechat_account_identity_probe') {
    const step = identityStepText(detail.step)
    return step ? `读不到电脑上登录的微信账号：${step}` : null
  }
  if (event === 'runtime_event_redacted') {
    return typeof detail.step === 'string' ? REDACTED_STEP_TEXT[detail.step] ?? null : null
  }
  return null
}
