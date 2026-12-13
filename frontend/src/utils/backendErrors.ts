/**
 * 本地服务（sidecar）启动 / 运行失败的中文恢复提示（docs/BACKEND-N7-SIDECAR-CONTRACT.md §3、§6）。
 *
 * - 契约 §3 的 17 个稳定错误码由 sidecar 的 error 帧给出，`message` 是它自带的固定中文说明。
 * - `HOST_*` 是桌面宿主自己的判定：EOF / 非 0 退出、协议帧非法、等待超时、启动程序失败等。
 *
 * 这里只补「用户接下来该做什么」。未登记的码原样显示，给通用建议，不猜原因。
 * 数据损坏类错误只引导用户处理数据目录，不提供自动清库或改注册表的入口（契约 §3 末段）。
 */

export interface BackendFailureHint {
  /** 一句话说明发生了什么 */
  title: string
  /** 用户可以做的事，按顺序 */
  actions: string[]
  /** 是否值得直接点「重试」：版本不匹配、数据损坏这类重试也不会好 */
  retryable: boolean
  /** 提示里需要展示数据目录位置 */
  showDataDir: boolean
}

const REINSTALL = '如果反复出现，请重新安装 Stella。'
const RETRY = '点「重新启动本地服务」再试一次。'

const HINTS: Record<string, BackendFailureHint> = {
  INVALID_ARGUMENTS: {
    title: '桌面程序没能正确启动本地服务',
    actions: [RETRY, REINSTALL],
    retryable: true,
    showDataDir: false
  },
  INIT_TIMEOUT: {
    title: '本地服务没有收到桌面程序的初始化信息',
    actions: [RETRY, REINSTALL],
    retryable: true,
    showDataDir: false
  },
  INIT_REQUIRED: {
    title: '本地服务在初始化前与桌面程序断开',
    actions: [RETRY, REINSTALL],
    retryable: true,
    showDataDir: false
  },
  INVALID_FRAME: {
    title: '桌面程序与本地服务的通信格式不一致',
    actions: ['桌面程序和本地服务可能来自不同版本。', '请重新安装 Stella。'],
    retryable: false,
    showDataDir: false
  },
  FRAME_TOO_LARGE: {
    title: '桌面程序与本地服务的通信格式不一致',
    actions: ['桌面程序和本地服务可能来自不同版本。', '请重新安装 Stella。'],
    retryable: false,
    showDataDir: false
  },
  PROTOCOL_UNSUPPORTED: {
    title: '桌面程序与本地服务的版本不匹配',
    actions: ['请重新安装 Stella，让两者来自同一个版本。'],
    retryable: false,
    showDataDir: false
  },
  API_KEY_INVALID: {
    title: '本地服务拒绝了这次启动生成的密钥',
    actions: [RETRY, REINSTALL],
    retryable: true,
    showDataDir: false
  },
  DATA_DIR_INVALID: {
    title: '数据目录无法使用',
    actions: ['确认下面的目录所在磁盘还有空间，并且当前用户可以写入。', '不要把数据目录设成快捷方式或链接。', RETRY],
    retryable: true,
    showDataDir: true
  },
  DATA_DIR_IN_USE: {
    title: '数据目录正被另一个本地服务占用',
    actions: [
      '可能还有一个 Stella 没有完全退出。从托盘图标退出它，或在任务管理器里结束 stella-backend.exe。',
      '不要删除数据目录里的 .sidecar.lock，进程退出后它会自动解除占用。',
      RETRY
    ],
    retryable: true,
    showDataDir: true
  },
  BIND_FAILED: {
    title: '本地服务无法占用本机端口',
    actions: ['安全软件可能拦截了本机回环端口，请允许 Stella 后重试。', RETRY],
    retryable: true,
    showDataDir: false
  },
  ACTIVE_ROLE_INVALID: {
    title: '运行中的角色数据丢失或损坏',
    actions: [
      'Stella 不会自动清理或改写你的数据。',
      '检查下面数据目录里 roles 文件夹中对应的角色文件是否被移动或修改；如果有备份，可以把它放回原处。',
      '修复后点「重新启动本地服务」。'
    ],
    retryable: true,
    showDataDir: true
  },
  RUNTIME_INIT_FAILED: {
    title: '本地运行时初始化失败',
    actions: ['数据库文件可能被其他程序占用或已损坏。', RETRY, REINSTALL],
    retryable: true,
    showDataDir: true
  },
  STARTUP_FAILED: {
    title: '本地服务启动失败',
    actions: [RETRY, REINSTALL],
    retryable: true,
    showDataDir: false
  },
  STARTUP_TIMEOUT: {
    title: '本地服务启动超时',
    actions: ['电脑繁忙时第一次启动会比较慢。', RETRY],
    retryable: true,
    showDataDir: false
  },
  SERVER_FAILED: {
    title: '本地服务在运行中意外停止',
    actions: [RETRY],
    retryable: true,
    showDataDir: false
  },
  SHUTDOWN_FAILED: {
    title: '本地服务上次没有完成清理',
    actions: [RETRY],
    retryable: true,
    showDataDir: false
  },
  SHUTDOWN_TIMEOUT: {
    title: '本地服务上次退出超时',
    actions: [RETRY],
    retryable: true,
    showDataDir: false
  },
  HOST_SPAWN_FAILED: {
    title: '无法运行本地服务程序',
    actions: ['安装可能不完整，或被安全软件拦截。', '请检查安全软件后重新安装 Stella。'],
    retryable: true,
    showDataDir: false
  },
  HOST_SIDECAR_EXITED: {
    title: '本地服务意外退出',
    actions: [RETRY, REINSTALL],
    retryable: true,
    showDataDir: false
  },
  HOST_PROTOCOL_INVALID: {
    title: '本地服务输出了无法识别的数据',
    actions: ['桌面程序和本地服务可能来自不同版本。', '请重新安装 Stella。'],
    retryable: false,
    showDataDir: false
  },
  HOST_READY_TIMEOUT: {
    title: '等待本地服务就绪超时',
    actions: [RETRY],
    retryable: true,
    showDataDir: false
  },
  HOST_KEY_FAILED: {
    title: '无法生成本次启动的密钥',
    actions: [RETRY],
    retryable: true,
    showDataDir: false
  },
  HOST_DATA_DIR_FAILED: {
    title: '无法创建数据目录',
    actions: ['确认下面的目录所在磁盘还有空间，并且当前用户可以写入。', RETRY],
    retryable: true,
    showDataDir: true
  },
  HOST_BACKEND_STOPPED: {
    title: '本地服务已停止',
    actions: [RETRY],
    retryable: true,
    showDataDir: false
  }
}

export function backendFailureHint(code: string): BackendFailureHint {
  return HINTS[code] ?? { title: '本地服务出现问题', actions: [RETRY, REINSTALL], retryable: true, showDataDir: false }
}

/** 契约 §3 的稳定错误码全集（供测试核对覆盖） */
export const SIDECAR_ERROR_CODES = Object.keys(HINTS).filter(code => !code.startsWith('HOST_'))
