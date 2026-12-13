/**
 * G27 / K29：微信发送暂停时的桌面通知。只有固定文案，不带联系人、消息正文和角色名。
 * 只在「没暂停 → 暂停」时发一条；应用刚打开时就已经在暂停，也算一次。
 */
export const SEND_PAUSE_NOTICE = {
  title: 'Stella：微信发送暂停',
  body: '上一条消息没能确认是否发出，之后的消息先停着。打开 Stella 核对后点「我已核对，继续发送」。'
} as const

/** G28 / K30：输入框里有不是她要发的文字时的通知；同样不带联系人和正文 */
export const SEND_PAUSE_FOREIGN_NOTICE = {
  title: 'Stella：微信发送暂停',
  body: '输入框里有不是她要发的文字，已暂停，请检查微信输入框。处理好后打开 Stella 点「我已核对，继续发送」。'
} as const

export function sendPauseNotice(cause: 'foreign_input' | 'unconfirmed') {
  return cause === 'foreign_input' ? SEND_PAUSE_FOREIGN_NOTICE : SEND_PAUSE_NOTICE
}

/** previous 为 null 表示还没读到过状态（刚启动） */
export function shouldNotifySendPause(previous: boolean | null, current: boolean): boolean {
  return current && previous !== true
}
