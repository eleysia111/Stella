/**
 * G26（v1.1.5 G22 遗留，D17 / K22a / K22 第 3 步）：收到的表情、图片怎么显示。
 * 读到的写「[表情]」，没读到的写「[表情，未能读取]」，悬停给原因；原始 XML 从不显示。
 */

export type InboundMediaKind = 'emoji' | 'animated_emoji' | 'image'
export type InboundMediaStatus = 'hydrated' | 'unavailable'

/** 入站事件 `wechat.inbound_message` 的 `media`（前端提出的 D17 补充，见 V1.1.6-TASKS §8 G26） */
export interface InboundMedia {
  kind: InboundMediaKind
  status: InboundMediaStatus
  /** D17 `media_status_reason`；hydrated 时为 null */
  reason?: string | null
}

export const MEDIA_KIND_LABELS: Readonly<Record<InboundMediaKind, string>> = {
  emoji: '表情',
  animated_emoji: '动图',
  image: '图片'
}

/** D17 + K22a + K22 第 3 步的 media_status_reason；未登记的原样显示 */
export const MEDIA_REASON_TEXT: Readonly<Record<string, string>> = {
  key_missing: '没有可用的图片密钥：本机派生的密钥校验没通过',
  cache_miss: '本机微信的缓存里没有这张图（可能还没下载原图）',
  decode_failed: '图片解不开、太大，或者是暂不支持的格式',
  unsupported: '这类内容还不支持读取',
  download_failed: '下载表情失败：超时、太大，或者地址不在允许的范围',
  cdn_missing: '消息里没有可用的表情下载地址',
  cdn_expired: '表情的下载地址已经失效（微信服务器返回找不到或拒绝访问）',
  http_error: '下载表情时网络出错，或者地址不在允许的范围',
  too_large: '表情太大（超过 20 MB），没有下载',
  aes_decrypt_failed: '表情是加密的，用消息里的密钥解不开',
  wxgf_unsupported: '这是微信自有格式的动图，暂时还读不了',
  timeout: '下载表情超时',
  disabled: '表情读取已关闭',
  model_no_vision: '读到了，但使用中的对话模型不能看图，只告诉了她「收到一张图」'
}

export function mediaReasonText(reason: string | null | undefined): string {
  if (!reason) return '原因未知'
  return MEDIA_REASON_TEXT[reason] ?? reason
}

/** 「[表情]」「[图片，未能读取]」；model_no_vision 读到了图但模型看不了，也算没读到 */
export function mediaPlaceholder(item: InboundMedia): string {
  const name = MEDIA_KIND_LABELS[item.kind] ?? item.kind
  return item.status === 'hydrated' && item.reason !== 'model_no_vision' ? `[${name}]` : `[${name}，未能读取]`
}

export function isMediaReadable(item: InboundMedia): boolean {
  return item.status === 'hydrated' && item.reason !== 'model_no_vision'
}

/** 运行日志里带 media 原因的事件：详情抽屉把 reason 翻成中文 */
export const MEDIA_LOG_EVENTS: ReadonlySet<string> = new Set([
  'stella_emoji_fetch_failed',
  'wechat_photo_decode_failed',
  'stella_inbound_media_hydrate_failed',
  'inbound_media_hydrate_failed'
])

/** 渠道页「最近动态」只写媒体占位，不写消息正文 */
export function mediaSummary(media: InboundMedia[] | null | undefined): string {
  return (media ?? []).map(mediaPlaceholder).join(' ')
}
