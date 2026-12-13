import { ElMessage, ElMessageBox, ElNotification } from 'element-plus'

/**
 * 消息 / 确认框 / 通知的唯一入口。业务代码不再直接 import ElMessage / ElMessageBox / ElNotification
 * （ui-guard 守卫会拦）。时长、位置、关闭键、危险确认按钮样式都在这里固定。
 */

const MESSAGE_DURATION = { success: 2000, info: 3000, warning: 4000, error: 5000 } as const

type MessageKind = keyof typeof MESSAGE_DURATION

function message(type: MessageKind, text: string) {
  return ElMessage({
    type,
    message: text,
    duration: MESSAGE_DURATION[type],
    showClose: type === 'error' || type === 'warning',
    grouping: true,
    offset: 24
  })
}

export interface ConfirmOptions {
  title: string
  message: string
  /** 危险操作：确认按钮红色，默认焦点落在「取消」 */
  danger?: boolean
  confirmText?: string
  cancelText?: string
}

/** 用户确认返回 true，取消或关闭返回 false；其余异常照常抛出，不吞掉。 */
async function confirm(options: ConfirmOptions): Promise<boolean> {
  try {
    await ElMessageBox.confirm(options.message, options.title, {
      type: options.danger ? 'warning' : undefined,
      confirmButtonText: options.confirmText ?? (options.danger ? '确认删除' : '确定'),
      cancelButtonText: options.cancelText ?? '取消',
      confirmButtonType: options.danger ? 'danger' : 'primary',
      customClass: options.danger ? 'stella-message-box is-danger' : 'stella-message-box',
      roundButton: true,
      closeOnClickModal: false,
      distinguishCancelAndClose: false,
      autofocus: !options.danger
    })
    return true
  } catch (error) {
    if (error === 'cancel' || error === 'close') return false
    throw error
  }
}

export interface NotifyOptions {
  title: string
  message?: string
  type?: MessageKind
  /** 毫秒；0 表示不自动关闭 */
  duration?: number
}

function notify(options: NotifyOptions) {
  return ElNotification({
    title: options.title,
    message: options.message,
    type: options.type ?? 'info',
    duration: options.duration ?? 4500,
    position: 'bottom-right',
    showClose: true
  })
}

export const feedback = {
  success: (text: string) => message('success', text),
  info: (text: string) => message('info', text),
  warning: (text: string) => message('warning', text),
  error: (text: string) => message('error', text),
  confirm,
  notify
}
