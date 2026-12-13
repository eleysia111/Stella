/**
 * G28（v1.1.7 K30）：微信发送失败、核对结果在诊断页翻成中文。
 *
 * 日志只有固定码（N8 K29 节「日志」），这里把码翻成中文；未登记的码原样显示，不猜。
 * - `wechat_send_unconfirmed`：`reason` 是 K27 步骤码；K30 起 `paste_failed` 带 `sub_reason`
 *   （`content_mismatch` 另带 `similarity`，两位小数），`timeout` 带 `last_step`
 * - `wechat_send_reconciled`（运行日志，K30 起同时落一条同名审计）：`outcome` + `reason`（核对项）+ `step`（K27 步骤码），
 *   审计还带 `sub_reason`、`last_step`、`similarity`
 * - `wechat_send_auto_resent`（K30）：未发出的一段自动重发了一次，`outcome` 为 sent / not_sent / unconfirmed
 * 字段与取值以 N8 K29 节（K30 修订）和 DIAGNOSTICS-LOGS-CONTRACT.md K30 节为准
 */

/** K27 步骤码：发送停在哪一步 */
export const SEND_STEP_TEXT: Readonly<Record<string, string>> = {
  target_invalid: '发送目标无效',
  identity_mismatch: '微信账号或联系人对不上',
  label_missing: '找不到联系人的显示名',
  contact_ambiguous: '搜到不止一个同名联系人',
  watermark_missing: '发送前没读到消息库的位置标记',
  uia_unavailable: '微信窗口没法操作（UIA 不可用）',
  open_chat_failed: '打不开聊天窗口',
  chat_mismatch: '打开的聊天不是要发的那个人',
  busy: '排队等发送超时',
  paste_failed: '粘贴后的检查没通过，没有按发送',
  not_landed: '按了发送，但没读回这条消息',
  timeout: '发送超时',
  worker_failed: '发送子进程出错',
  // K46b：发图片和动图
  media_invalid: '要发的图片文件不能用（不存在、太大或格式不对）',
  input_box_missing: '找不到微信的输入框，没有粘贴',
  input_busy: '输入框里已经有内容（或读不到），没有动它'
}

/** K46b：这次发的是什么（文字发送不带这一项） */
export const SEND_MEDIA_TEXT: Readonly<Record<string, string>> = {
  image: '图片',
  sticker: '动图表情'
}

/** K46b：输入框是怎么找到的 */
export const INPUT_BOX_SOURCE_TEXT: Readonly<Record<string, string>> = {
  uia: '按微信界面控件定位',
  pixel: '按画面像素定位'
}

/** K30：`paste_failed` 是哪项检查没通过 */
export const PASTE_CHECK_TEXT: Readonly<Record<string, string>> = {
  content_mismatch: '输入框里的文字和要发的对不上',
  chat_title_mismatch: '那一刻聊天窗口的标题对不上',
  readback_unavailable: '读不到输入框里的文字',
  enter_unknown: '按回车时出错，可能已经发出',
  media_not_submitted: '图片没能放进输入框，没有按发送'
}

/** K30：`timeout` 时做到了哪一步 */
export const SEND_LAST_STEP_TEXT: Readonly<Record<string, string>> = {
  prepare: '打开本地消息库、确认联系人',
  activate: '把微信调到前台',
  search: '搜索联系人',
  open_chat: '打开聊天窗口',
  paste: '粘贴',
  readback: '读回核对'
}

export const RECONCILE_OUTCOME_TEXT: Readonly<Record<string, string>> = {
  landed: '已发出',
  not_sent: '未发出',
  held: '保持暂停'
}

/**
 * 核对项（K30 修订后的十三项）。K29 的 `input_cleared`、`input_residual` 不再出现，
 * 保留是为了 v1.1.6 时落盘的旧日志还能读懂
 */
export const RECONCILE_REASON_TEXT: Readonly<Record<string, string>> = {
  readback: '在消息库里读到了这条',
  sent_from_input: '输入框里正是她要发的，补按了回车，已读回',
  input_empty: '输入框是空的',
  input_not_empty: '输入框里还有东西（可能是没发出的图片），没有动它',
  foreign_input: '输入框里有不是她要发的文字，没有动它',
  enter_unconfirmed: '输入框里是她要发的，按了回车但没读回',
  input_cleared: '清掉了输入框里的残留（v1.1.6）',
  input_residual: '输入框里的残留清不掉（v1.1.6）',
  input_unreadable: '读不到输入框',
  chat_unavailable: '打不开或切错了聊天窗口',
  uia_unavailable: '微信窗口没法操作（UIA 不可用）',
  identity_mismatch: '微信账号或联系人对不上',
  reconcile_failed: '核对过程出错',
  not_started: '还没粘贴就停下了',
  busy: '排队等发送超时',
  circuit_open: '发送已经暂停'
}

/** K30：自动重发一次的结果 */
export const AUTO_RESEND_OUTCOME_TEXT: Readonly<Record<string, string>> = {
  sent: '重发成功',
  not_sent: '重发也没发出，放进「需要处理的回复」',
  unconfirmed: '重发结果不明，按暂停处理'
}

export const SEND_LOG_EVENTS: ReadonlySet<string> = new Set(['wechat_send_unconfirmed', 'wechat_send_reconciled', 'wechat_send_auto_resent'])

const text = (map: Readonly<Record<string, string>>, value: unknown): string | null =>
  typeof value === 'string' && value ? map[value] ?? value : null

/** 相似度保留两位小数；不是 0–1 的数不显示 */
export function formatSimilarity(value: unknown): string | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1 ? value.toFixed(2) : null
}

export interface SendLogItem {
  label: string
  value: string
  mono?: boolean
}

/** 详情抽屉的键值项；不是发送事件或没有可翻译的字段时返回空数组 */
export function sendLogItems(event: string, detail: Record<string, unknown>): SendLogItem[] {
  if (!SEND_LOG_EVENTS.has(event)) return []
  const items: SendLogItem[] = []
  const media = text(SEND_MEDIA_TEXT, detail.media)
  if (media) items.push({ label: '发的是', value: media })
  if (event === 'wechat_send_auto_resent') {
    const outcome = text(AUTO_RESEND_OUTCOME_TEXT, detail.outcome)
    return outcome ? [{ label: '结果', value: outcome }] : []
  }
  if (event === 'wechat_send_reconciled') {
    const outcome = text(RECONCILE_OUTCOME_TEXT, detail.outcome)
    if (outcome) items.push({ label: '核对结果', value: outcome })
    const reason = text(RECONCILE_REASON_TEXT, detail.reason)
    if (reason) items.push({ label: '依据', value: reason })
  }
  // unconfirmed 的步骤码在 reason，核对（含审计）的在 step；子原因、停在哪一步、相似度两者都可能带
  const step = text(SEND_STEP_TEXT, event === 'wechat_send_unconfirmed' ? detail.reason : detail.step)
  if (step) items.push({ label: '停在', value: step })
  const check = text(PASTE_CHECK_TEXT, detail.sub_reason)
  if (check) items.push({ label: '没通过的检查', value: check })
  const similarity = formatSimilarity(detail.similarity)
  if (similarity) items.push({ label: '相似度', value: similarity, mono: true })
  const last = text(SEND_LAST_STEP_TEXT, detail.last_step)
  if (last) items.push({ label: '超时时做到', value: last })
  const box = text(INPUT_BOX_SOURCE_TEXT, detail.box)
  if (box) items.push({ label: '输入框', value: box })
  return items
}

/**
 * 列表行的补充说明：「微信发送结果不明 · 粘贴后的检查没通过，没有按发送 · 输入框里的文字和要发的对不上（相似度 0.42）」
 * 返回 null 表示没有可补的
 */
export function sendLogSummary(event: string, detail: Record<string, unknown>): string | null {
  if (!SEND_LOG_EVENTS.has(event)) return null
  if (event === 'wechat_send_auto_resent') return text(AUTO_RESEND_OUTCOME_TEXT, detail.outcome)
  if (event === 'wechat_send_unconfirmed') {
    const parts: string[] = []
    const media = text(SEND_MEDIA_TEXT, detail.media)
    if (media) parts.push(media)
    const step = text(SEND_STEP_TEXT, detail.reason)
    if (step) parts.push(step)
    const check = text(PASTE_CHECK_TEXT, detail.sub_reason)
    const similarity = formatSimilarity(detail.similarity)
    if (check) parts.push(similarity ? `${check}（相似度 ${similarity}）` : check)
    const last = text(SEND_LAST_STEP_TEXT, detail.last_step)
    if (last) parts.push(`停在「${last}」`)
    return parts.length ? parts.join(' · ') : null
  }
  const parts = [text(RECONCILE_OUTCOME_TEXT, detail.outcome), text(RECONCILE_REASON_TEXT, detail.reason)].filter(Boolean)
  return parts.length ? parts.join(' · ') : null
}
