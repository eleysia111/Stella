import type { ChannelStatus } from '@/api/wechatChannel'

/** 渠道状态 → 状态灯与文案（N8 §4.2 status 枚举） */
export const CHANNEL_STATUS: Record<ChannelStatus, { light: 'ok' | 'warn' | 'error' | 'offline' | 'unknown'; label: string }> = {
  disconnected: { light: 'offline', label: '未连接' },
  checking: { light: 'unknown', label: '正在检测' },
  awaiting_login: { light: 'warn', label: '等待微信登录' },
  awaiting_account: { light: 'warn', label: '等待选择账号' },
  awaiting_allowlist: { light: 'warn', label: '等待选择会话' },
  awaiting_primary_user: { light: 'warn', label: '等待指定「这就是我」' },
  starting: { light: 'unknown', label: '正在启动' },
  connected: { light: 'ok', label: '监听中' },
  degraded: { light: 'warn', label: '已降级' },
  stopping: { light: 'unknown', label: '正在停止' },
  failed: { light: 'error', label: '启动失败' }
}

export function statusOf(status: string | null | undefined) {
  return CHANNEL_STATUS[status as ChannelStatus] ?? { light: 'unknown' as const, label: status || '未知' }
}

/** 会话最近活跃时间；没有时说明原因，不显示空白 */
export const NO_ACTIVITY = '没有最近聊天'

/** 文件传输助手这类不适合回复的会话，勾选前提示 */
export function conversationNote(label: string) {
  return label === '文件传输助手' ? '不建议勾选' : ''
}
