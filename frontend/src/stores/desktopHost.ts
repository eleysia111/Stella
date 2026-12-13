/**
 * 桌面宿主（Tauri）与本地服务 sidecar 的连接状态（F14，docs/BACKEND-N7-SIDECAR-CONTRACT.md §6）。
 *
 * - 宿主收到 sidecar 的 ready 帧后，`backend_connection` 才返回 origin、API 前缀与本次密钥（帧里的 scope 前端不用，D24）；
 *   失败返回稳定错误码。前端不猜端口、不探 /healthz。
 * - 密钥只放在 apiClient 的内存里，不写 localStorage / sessionStorage。
 * - 宿主推送 `backend://status`：运行中故障转到失败页；重启后的新一代 ready 时重新取连接（新密钥）。
 * - 双击 .sor：宿主把文件排队并推送 `stella://role-package`，这里取走后交给角色库的导入对话框。
 *
 * 浏览器里（vite 开发、fixture）没有宿主：phase 为 browser，什么都不做，请求照旧走同源 /api。
 */

import { defineStore } from 'pinia'
import { ref, shallowRef } from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { setApiKeyFromDesktopHost, setApiOriginFromDesktopHost } from '@/api/client'
import router from '@/router'
import { useCompanionStore } from './companion'

export type DesktopPhase = 'browser' | 'connecting' | 'ready' | 'failed'

interface BackendConnection {
  generation: number
  base_url: string
  api_prefix: string
  /** sidecar ready 帧原样转来；D24 起前端不再用范围，忽略 */
  scope_id?: string
  api_key: string
  channels: boolean
}

export interface BackendFailure {
  code: string
  message: string
}

type BackendStatus =
  | { state: 'starting'; generation: number }
  | { state: 'ready'; generation: number }
  | { state: 'failed'; generation: number; code: string; message: string }
  | { state: 'stopped'; generation: number }

interface PendingPackage {
  id: number
  file_name: string
}

function asFailure(value: unknown): BackendFailure {
  const item = value as Partial<BackendFailure> | null
  if (item && typeof item.code === 'string' && typeof item.message === 'string') {
    return { code: item.code, message: item.message }
  }
  return { code: 'HOST_INTERNAL', message: '桌面程序内部错误' }
}

export const useDesktopHostStore = defineStore('desktopHost', () => {
  const inHost = isTauri()
  const phase = ref<DesktopPhase>(inHost ? 'connecting' : 'browser')
  const failure = ref<BackendFailure | null>(null)
  const dataDir = ref<string | null>(null)
  /** 双击打开、等待导入的角色包（.sor，或命令行传入的旧 .stella）；角色库逐个取走 */
  const pendingImports = shallowRef<File[]>([])
  const importError = ref<string | null>(null)
  /**
   * 后端是否接入聊天渠道（sidecar ready 帧的 capabilities.channels）。
   * 浏览器开发模式连的是完整服务，按有渠道处理；桌面版 sidecar 不接微信时为 false（F-V7）。
   */
  const channels = ref(true)

  let generation = 0
  let initialized = false
  /** 同一时间只有一个取连接的请求；宿主事件和用户重试都复用它 */
  let connecting: Promise<void> | null = null

  function connect(): Promise<void> {
    phase.value = 'connecting'
    failure.value = null
    connecting ??= (async () => {
      try {
        const connection = await invoke<BackendConnection>('backend_connection')
        generation = connection.generation
        setApiOriginFromDesktopHost(connection.base_url)
        setApiKeyFromDesktopHost(connection.api_key)
        channels.value = connection.channels !== false
        phase.value = 'ready'
        await bindActiveRole()
        await collectRolePackages()
      } catch (cause) {
        await fail(asFailure(cause))
      } finally {
        connecting = null
      }
    })()
    return connecting
  }

  /** 查看运行中的伴侣；读不到时保持空状态，由各页显示，不猜角色 */
  async function bindActiveRole() {
    const companion = useCompanionStore()
    await companion.load()
    companion.viewActive()
  }

  async function fail(value: BackendFailure) {
    failure.value = value
    phase.value = 'failed'
    try {
      dataDir.value = await invoke<string>('data_dir_path')
    } catch {
      dataDir.value = null
    }
  }

  /** 关掉旧进程（等它退出、释放数据目录锁）后换新密钥启动 */
  async function restart() {
    phase.value = 'connecting'
    failure.value = null
    try {
      await invoke('restart_backend')
    } catch {
      // 重启命令本身不返回业务错误；结果以 backend_connection 为准
    }
    await connect()
  }

  async function collectRolePackages() {
    if (phase.value !== 'ready') return
    let pending: PendingPackage[]
    try {
      pending = await invoke<PendingPackage[]>('pending_role_packages')
    } catch {
      return
    }
    const files: File[] = []
    for (const item of pending) {
      try {
        const bytes = await invoke<ArrayBuffer>('take_role_package', { id: item.id })
        files.push(new File([bytes], item.file_name))
      } catch (cause) {
        importError.value = typeof cause === 'string' ? cause : `无法读取「${item.file_name}」`
      }
    }
    if (!files.length && !importError.value) return
    pendingImports.value = [...pendingImports.value, ...files]
    if (router.currentRoute.value.path !== '/roles') await router.push('/roles')
  }

  function takeNextImport(): File | null {
    const [next, ...rest] = pendingImports.value
    pendingImports.value = rest
    return next ?? null
  }

  function clearImportError() {
    importError.value = null
  }

  async function init() {
    if (!inHost || initialized) return
    initialized = true
    await listen<BackendStatus>('backend://status', event => {
      const status = event.payload
      if (status.generation < generation) return
      if (status.state === 'failed') {
        void fail({ code: status.code, message: status.message })
      } else if ((status.state === 'starting' || status.state === 'ready') && status.generation > generation) {
        // 新的一代（重启后）：旧密钥和端口都失效了，等它就绪后重新取连接
        void connect()
      }
    })
    await listen('stella://role-package', () => {
      void collectRolePackages()
    })
    await connect()
  }

  return {
    inHost,
    phase,
    failure,
    dataDir,
    pendingImports,
    importError,
    channels,
    init,
    restart,
    takeNextImport,
    clearImportError
  }
})
