import axios, { AxiosInstance, AxiosRequestConfig } from 'axios'

interface RequestConfig extends AxiosRequestConfig {
  showError?: boolean
}

/**
 * 开发期默认 API Key，只在 vite dev 下生效；生产构建里 __STELLA_DEV__ 被替换为
 * false，这段连同字面量一起被摇掉。
 *
 * 不能用 `new Function('return import.meta')` 去判断：函数体不是 module 上下文，
 * `import.meta` 会直接抛 SyntaxError 并被 catch 吞掉，结果 key 永远是 null，
 * 对真实后端全部 401。fixture 不校验 X-API-Key，所以这个洞只在真机暴露。
 *
 * 也不能直接写 `import.meta.env.DEV`：契约测试把本文件转成 CommonJS 丢进 vm，
 * `import.meta` 在那里是解析期错误。`typeof` 对未声明标识符不抛错，
 * 测试环境下取到 "undefined"，自然退回 null。
 */
function getDevDefaultKey(): string | null {
  const dev = typeof __STELLA_DEV__ !== 'undefined' && __STELLA_DEV__
  return dev ? 'stella_desktop_temporary_key_for_acceptance_20261030' : null
}

/**
 * fixture 模式：dev server 且显式指向 fixture（STELLA_FIXTURE=1 或设置了 VITE_PROXY_TARGET，见 vite.config.ts）。
 * 只有这时才补 fixture 用的 Bearer token；此前无条件补，真实后端也会收到（审计 F6）。
 */
function isFixtureMode(): boolean {
  return typeof __STELLA_FIXTURE__ !== 'undefined' && __STELLA_FIXTURE__
}

class ApiClient {
  private client: AxiosInstance
  private baseURL: string
  private apiKey: string | null = getDevDefaultKey()

  constructor() {
    this.baseURL = API_PREFIX
    this.client = axios.create({
      baseURL: this.baseURL,
      timeout: 30000,
      headers: {
        'Content-Type': 'application/json'
      }
    })

    // 请求拦截器
    this.client.interceptors.request.use(
      (config) => {
        if (this.apiKey) {
          config.headers.set('X-API-Key', this.apiKey)
        }
        if (isFixtureMode() && !config.headers.get('Authorization')) {
          config.headers.set('Authorization', 'Bearer fixture-token')
        }
        return config
      },
      (error) => {
        return Promise.reject(error)
      }
    )

    // 响应拦截器
    this.client.interceptors.response.use(
      (response) => {
        return response.data
      },
      (error) => {
        return Promise.reject(error)
      }
    )
  }

  setApiKeyFromDesktopHost(key: string) {
    if (key.length < 32) {
      throw new Error('Desktop API key must contain at least 32 characters')
    }
    this.apiKey = key
  }

  /**
   * 桌面宿主收到 sidecar ready 帧后给出 origin（如 http://127.0.0.1:49152，不含路径）。
   * endpoints 已带 /v1，所以 baseURL 是 origin + "/api"，不能拼成两个 /v1（N7 契约 §2）。
   * 传 null 回到同源 /api（vite 开发代理）。
   */
  setApiOrigin(origin: string | null) {
    this.baseURL = origin ? `${origin.replace(/\/+$/, '')}${API_PREFIX}` : API_PREFIX
    this.client.defaults.baseURL = this.baseURL
  }

  /** 不走 axios 的请求（fetch 版 SSE、Blob、AI 流）用的完整 URL，与 axios 同一个 base */
  url(path: string) {
    return `${this.baseURL}${path}`
  }

  /** 给不走 axios 的请求（fetch 版 SSE、Blob 下载）用，规则与拦截器一致 */
  authHeaders(): Record<string, string> {
    const headers: Record<string, string> = {}
    if (this.apiKey) headers['X-API-Key'] = this.apiKey
    if (isFixtureMode()) headers.Authorization = 'Bearer fixture-token'
    return headers
  }

  get<T = any>(url: string, config?: RequestConfig) {
    return this.client.get<any, T>(url, config)
  }

  post<T = any>(url: string, data?: any, config?: RequestConfig) {
    return this.client.post<any, T>(url, data, config)
  }

  put<T = any>(url: string, data?: any, config?: RequestConfig) {
    return this.client.put<any, T>(url, data, config)
  }

  patch<T = any>(url: string, data?: any, config?: RequestConfig) {
    return this.client.patch<any, T>(url, data, config)
  }

  delete<T = any>(url: string, config?: RequestConfig) {
    return this.client.delete<any, T>(url, config)
  }
}

/** 后端路径前缀；与 origin 无关，后端返回的素材 url（/api/v1/...）也按它去掉前缀 */
export const API_PREFIX = '/api'

export const apiClient = new ApiClient()

export function setApiKeyFromDesktopHost(key: string) {
  apiClient.setApiKeyFromDesktopHost(key)
}

export function setApiOriginFromDesktopHost(origin: string | null) {
  apiClient.setApiOrigin(origin)
}
