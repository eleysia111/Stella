/**
 * 设置 API 服务
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, unwrap } from './response'

/**
 * 供应商测试的请求超时。后端测试生成最长等 30 秒（列模型 8 秒），前端要比它长，
 * 否则后端还在等思考型模型时前端先断开，显示的就不是后端的真实结果。
 */
export const PROVIDER_TEST_TIMEOUT_MS = 40_000
/** 生图测试要画两张图，比对话测试慢得多 */
export const IMAGE_PROVIDER_TEST_TIMEOUT_MS = 130_000

export interface ApiConfig {
  baseUrl: string
  apiKey: string
  apiKeyConfigured?: boolean
  timeout: number
  retryAttempts: number
}

/** 协议类型以后端 schema 为准（backend/app/schemas.py ProviderCreate.type） */
export type ProviderType = 'openai' | 'custom'

/**
 * N12 §2：供应商分两类。对话（chat）给伴侣聊天、生成角色、看图打标签；生图（image）画表情包，
 * 只支持 OpenAI 兼容的 images/generations 与 images/edits。旧数据没有 kind 一律视为 chat；创建后不能改。
 */
export type ProviderKind = 'chat' | 'image'

export const providerKindOf = (provider: Pick<ProviderConfig, 'kind'> | null | undefined): ProviderKind =>
  provider?.kind === 'image' ? 'image' : 'chat'

export interface ProviderConfig {
  id: string
  /** N12 §2；没有这个字段的旧数据是对话供应商 */
  kind?: ProviderKind
  name: string
  type: ProviderType
  endpoint: string
  apiKey: string
  apiKeyConfigured?: boolean
  enabled: boolean
  description?: string
  /** 返工文档 N1：保存时提交、读取时返回的模型 */
  selected_model?: string | null
  /** 返工文档 N1：使用中的供应商；旧后端没有这个字段。对话和生图各有一个使用中（N12 §2），这里只表示本类里的那个 */
  active?: boolean
  /**
   * D10（K11）：两种测试各自最近一次的结果，没测过的那一项不出现；配置指纹变了两项一起清空。
   * 界面只读这个字段。
   */
  last_tests?: ProviderLastTests | null
  /** @deprecated D10 起只保留一版（取 last_tests 里较新的一项），下个版本删除；前端不再读 */
  last_test?: ProviderLastTest | null
}

export interface ProviderLastTests {
  models?: ProviderLastTest
  generation?: ProviderLastTest
  /** N12 §2：生图供应商的「测试生成一张」 */
  image?: ImageProviderTest
}

/**
 * N12 §2：生图测试三步——images/generations（256×256 透明底）、images/edits（带第 1 步的图）、透明通道检查。
 * ok 为三项都通过（K19a）；设为使用中只看 generations_ok，edits_ok 为 false 时仍可设，但画不了表情包。
 * edits 那一步失败时接口照样返回 200，error_code 是 edits 的错误码。
 */
export interface ImageProviderTest {
  mode: 'image'
  ok: boolean
  latency_ms: number | null
  tested_at: string
  error_code?: string | null
  generations_ok: boolean
  edits_ok: boolean
  transparent: boolean
}

export interface ProviderLastTest {
  mode: 'models' | 'generation'
  ok: boolean
  latency_ms: number | null
  tested_at: string
  error_code?: string | null
}

/** 写接口统一带回是否已生效（返工文档 §0 第 2 条） */
export interface AppliedState {
  applied: boolean
  requires_restart: boolean
}

/** 新建时提交的字段；apiKey 只写不读，空串表示不配置 */
export interface ProviderInput {
  id: string
  /** 只在新建时提交；省略 = chat */
  kind?: ProviderKind
  name: string
  type: ProviderType
  endpoint: string
  apiKey?: string
  selected_model: string | null
  enabled: boolean
  description: string
}

/** 编辑时提交的字段；不带 apiKey = 不修改已保存的密钥 */
export type ProviderPatch = Partial<Omit<ProviderInput, 'id' | 'kind'>>

export type ProviderTestMode = 'models' | 'generation'

/** R3：models 模式只请求模型列表；generation 用 selected_model 发一次极短请求 */
export interface ProviderTestResult {
  /** 只有 models 模式返回 id / tested（R3 契约）；文案按请求时的模式选，不依赖这两个字段 */
  id?: string
  tested?: ProviderTestMode
  reachable: boolean
  latency_ms: number | null
  /** models 模式 */
  modelCount?: number
  /** generation 模式 */
  model?: string
  generation_ok?: boolean
}

/**
 * V1-B2（审计 §3.1）：测试表单里还没保存的配置。
 * 省略 apiKey = 编辑已保存的供应商、沿用已保存的 key，此时必须带 provider_id，且 endpoint 不能改。
 */
export interface ProviderDraftTestInput {
  mode: ProviderTestMode
  type: ProviderType
  endpoint: string
  apiKey?: string
  selected_model: string | null
  provider_id: string | null
}

/** models 模式比已保存供应商的测试多返回模型列表，表单直接用它填下拉框 */
export interface ProviderDraftTestResult extends ProviderTestResult {
  models?: ProviderModel[]
}

export interface ProviderModel {
  id: string
  name: string
}

/** N1 */
export interface ActiveProviderResult extends AppliedState {
  provider_id: string
  model: string
}

export interface ActiveProviderSnapshot {
  /**
   * 使用中的供应商：对象 = 后端标出的那一个；null = 后端明确表示没有；
   * undefined = 列表里没有任何 `active` 字段（N1 未交付），界面显示「未知」，不拿第一个启用的顶替。
   */
  active: ProviderConfig | null | undefined
  total: number
}

export interface AdvancedSettings {
  logLevel: 'debug' | 'info' | 'warn' | 'error'
  enableCache: boolean
  cacheTTL: number
  enableMetrics: boolean
  autoBackup: boolean
}

export interface Settings {
  api: ApiConfig
  providers: ProviderConfig[]
  advanced: AdvancedSettings
}

// ---------------------------------------------------------------- 设置页（F8）：连接与高级设置

export type AdvancedKey = keyof AdvancedSettings

export const ADVANCED_KEYS: AdvancedKey[] = ['logLevel', 'enableCache', 'cacheTTL', 'enableMetrics', 'autoBackup']

/** 「恢复默认值」用；与后端 app/desktop.py 的 DEFAULT_SETTINGS 一致 */
export const ADVANCED_DEFAULTS: AdvancedSettings = {
  logLevel: 'info',
  enableCache: true,
  cacheTTL: 3600,
  enableMetrics: true,
  autoBackup: false
}

/** R6：某一项高级设置当前是否被服务读取 */
export interface SettingStatus {
  applied: boolean
  requires_restart: boolean
  supported: boolean
}

/**
 * null：后端没有返回 advanced_status（R6 未交付），界面标「状态未知」，不当作已生效。
 * 某个 key 缺失或形状不对：同样按未知处理。
 */
export type AdvancedStatus = Partial<Record<AdvancedKey, SettingStatus>> | null

export interface ConnectionSettings {
  baseUrl: string
  timeout: number
  retryAttempts: number
  /** 宿主是否已注入 API 密钥；null = 后端没说 */
  apiKeyConfigured: boolean | null
}

export interface PreferencesSnapshot {
  connection: ConnectionSettings
  advanced: AdvancedSettings
  advancedStatus: AdvancedStatus
}

/** 写接口返回的整体生效状态（返工文档 §0 第 2 条）；后端没给就是 null */
export interface SaveOutcome {
  applied: boolean | null
  requiresRestart: boolean | null
}

const LOG_LEVELS: AdvancedSettings['logLevel'][] = ['debug', 'info', 'warn', 'error']

function parseSettingStatus(value: unknown): SettingStatus | undefined {
  const item = value as Partial<SettingStatus> | null
  if (!item || typeof item !== 'object') return undefined
  if (typeof item.applied !== 'boolean' || typeof item.requires_restart !== 'boolean' || typeof item.supported !== 'boolean') {
    return undefined
  }
  return { applied: item.applied, requires_restart: item.requires_restart, supported: item.supported }
}

export function parseAdvancedStatus(value: unknown): AdvancedStatus {
  if (!value || typeof value !== 'object') return null
  const status: Partial<Record<AdvancedKey, SettingStatus>> = {}
  for (const key of ADVANCED_KEYS) {
    const item = parseSettingStatus((value as Record<string, unknown>)[key])
    if (item) status[key] = item
  }
  return status
}

/** 值的类型不对时退回默认值；这些是表单初值，不是状态，退回默认不会冒充「已生效」 */
export function parseAdvanced(value: unknown): AdvancedSettings {
  const item = (value && typeof value === 'object' ? value : {}) as Partial<AdvancedSettings>
  const bool = (key: 'enableCache' | 'enableMetrics' | 'autoBackup') =>
    typeof item[key] === 'boolean' ? (item[key] as boolean) : ADVANCED_DEFAULTS[key]
  return {
    logLevel: LOG_LEVELS.includes(item.logLevel as AdvancedSettings['logLevel']) ? (item.logLevel as AdvancedSettings['logLevel']) : ADVANCED_DEFAULTS.logLevel,
    enableCache: bool('enableCache'),
    cacheTTL: Number.isInteger(item.cacheTTL) ? (item.cacheTTL as number) : ADVANCED_DEFAULTS.cacheTTL,
    enableMetrics: bool('enableMetrics'),
    autoBackup: bool('autoBackup')
  }
}

export function parseConnection(value: unknown): ConnectionSettings {
  const item = (value && typeof value === 'object' ? value : {}) as Partial<ApiConfig>
  return {
    baseUrl: typeof item.baseUrl === 'string' ? item.baseUrl : '',
    timeout: Number.isInteger(item.timeout) ? (item.timeout as number) : 30000,
    retryAttempts: Number.isInteger(item.retryAttempts) ? (item.retryAttempts as number) : 0,
    apiKeyConfigured: typeof item.apiKeyConfigured === 'boolean' ? item.apiKeyConfigured : null
  }
}

function parseOutcome(value: Record<string, unknown>): SaveOutcome {
  return {
    applied: typeof value.applied === 'boolean' ? value.applied : null,
    requiresRestart: typeof value.requires_restart === 'boolean' ? value.requires_restart : null
  }
}

function withoutSecrets(value: any): any {
  if (Array.isArray(value)) return value.map(withoutSecrets)
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([key, item]) =>
      [key, key.toLowerCase() === 'apikey' ? '' : withoutSecrets(item)]))
  }
  return value
}

class SettingsService {
  private migrateLegacySecrets() {
    for (const key of ['stella_api_config', 'stella_providers', 'stella_advanced_settings']) {
      try {
        if (typeof localStorage === 'undefined') return
        const item = localStorage.getItem(key)
        if (item === null) continue
        localStorage.setItem(key, JSON.stringify(withoutSecrets(JSON.parse(item))))
      } catch (error) {
        try { localStorage.removeItem(key) } catch { /* localStorage may be unavailable */ }
        console.error('Failed to migrate cached settings:', error)
      }
    }
  }

  async getSettings(key?: string) {
    this.migrateLegacySecrets()
    try {
      const url = key ? API_ENDPOINTS.settingsGet(key) : API_ENDPOINTS.settings
      return unwrap(await apiClient.get<Envelope<any>>(url))
    } catch (error) {
      console.error('Failed to get settings:', error)
      return null
    }
  }

  /** 控制台用：读取供应商列表并找出使用中的那一个；失败照常抛出 */
  async getActiveProvider(signal?: AbortSignal): Promise<ActiveProviderSnapshot> {
    const data = unwrap(await apiClient.get<Envelope<Partial<Settings>>>(API_ENDPOINTS.settings, { signal }))
    const providers = Array.isArray(data.providers) ? data.providers : []
    const known = providers.some(item => typeof item?.active === 'boolean')
    // 伴侣说话用的是对话供应商；使用中的生图供应商另算（N12 §2），不能顶替
    return {
      active: known ? providers.find(item => item.active === true && providerKindOf(item) === 'chat') ?? null : undefined,
      total: providers.length
    }
  }

  /** 供应商中心用：读取完整列表；失败照常抛出，由页面显示错误态 */
  async listProviders(signal?: AbortSignal): Promise<ProviderConfig[]> {
    const data = unwrap(await apiClient.get<Envelope<Partial<Settings>>>(API_ENDPOINTS.settings, { signal }))
    return Array.isArray(data.providers) ? data.providers : []
  }

  async createProvider(input: ProviderInput) {
    return unwrap(await apiClient.post<Envelope<ProviderConfig & AppliedState>>(API_ENDPOINTS.providers, input))
  }

  async patchProvider(id: string, patch: ProviderPatch) {
    return unwrap(await apiClient.put<Envelope<ProviderConfig & AppliedState>>(API_ENDPOINTS.provider(encodeURIComponent(id)), patch))
  }

  async removeProvider(id: string) {
    return unwrap(await apiClient.delete<Envelope<{ deleted: boolean } & Partial<AppliedState>>>(API_ENDPOINTS.provider(encodeURIComponent(id))))
  }

  /** B-P1：向厂商拉取模型列表，失败按 R2 的 UPSTREAM_* 抛出 */
  async listProviderModels(id: string, signal?: AbortSignal): Promise<ProviderModel[]> {
    const data = unwrap(await apiClient.get<Envelope<{ provider_id: string; models: ProviderModel[] }>>(
      API_ENDPOINTS.providerModels(encodeURIComponent(id)), { signal }))
    return Array.isArray(data.models) ? data.models : []
  }

  /** N1：设为使用中（对话） */
  async setActiveProvider(id: string): Promise<ActiveProviderResult> {
    return unwrap(await apiClient.put<Envelope<ActiveProviderResult>>(API_ENDPOINTS.activeProvider, { provider_id: id }))
  }

  /** N12 §2（K19a）：设为使用中（生图）；没有一次 generations 成功的测试时 409 CONFLICT reason=image_test_required */
  async setActiveImageProvider(id: string): Promise<ActiveProviderResult> {
    return unwrap(await apiClient.put<Envelope<ActiveProviderResult>>(API_ENDPOINTS.activeImageProvider, { provider_id: id }))
  }

  /** N12 §2（K19a）：不再使用任何生图供应商（画表情包随之不可用） */
  async clearActiveImageProvider(): Promise<AppliedState> {
    return unwrap(await apiClient.delete<Envelope<AppliedState>>(API_ENDPOINTS.activeImageProvider))
  }

  async updateSettings(settings: Partial<Settings>) {
    try {
      return unwrap(await apiClient.post<Envelope<Settings>>(API_ENDPOINTS.settingsUpdate, settings))
    } catch (error) {
      console.error('Failed to update settings:', error)
      throw error
    }
  }

  async updateApiConfig(config: Partial<ApiConfig>) {
    try {
      return unwrap(await apiClient.post<Envelope<ApiConfig>>(`${API_ENDPOINTS.settings}/api`, config))
    } catch (error) {
      console.error('Failed to update API config:', error)
      throw error
    }
  }

  async addProvider(provider: ProviderConfig) {
    try {
      return unwrap(await apiClient.post<Envelope<ProviderConfig>>(`${API_ENDPOINTS.settings}/providers`, provider))
    } catch (error) {
      console.error('Failed to add provider:', error)
      throw error
    }
  }

  async updateProvider(id: string, provider: Partial<ProviderConfig>) {
    try {
      const { name, type, endpoint, apiKey, enabled, description } = provider
      return unwrap(await apiClient.put<Envelope<ProviderConfig>>(`${API_ENDPOINTS.settings}/providers/${encodeURIComponent(id)}`,
        { name, type, endpoint, apiKey, enabled, description }))
    } catch (error) {
      console.error('Failed to update provider:', error)
      throw error
    }
  }

  async deleteProvider(id: string) {
    try {
      return unwrap(await apiClient.delete<Envelope<{ deleted: boolean }>>(`${API_ENDPOINTS.settings}/providers/${encodeURIComponent(id)}`))
    } catch (error) {
      console.error('Failed to delete provider:', error)
      throw error
    }
  }

  /** 不落库、不写 last_test；失败直接抛出，由表单按 error.code 显示 */
  async testProviderDraft(input: ProviderDraftTestInput): Promise<ProviderDraftTestResult> {
    return unwrap(await apiClient.post<Envelope<ProviderDraftTestResult>>(API_ENDPOINTS.providerDraftTest, input,
      { timeout: PROVIDER_TEST_TIMEOUT_MS }))
  }

  /** N12 §2：生图供应商「测试生成一张」，结果同时写进 last_tests.image；会调用两次生图，产生少量费用 */
  async testImageProvider(id: string): Promise<ImageProviderTest> {
    return unwrap(await apiClient.post<Envelope<ImageProviderTest>>(API_ENDPOINTS.providerTest(encodeURIComponent(id)), { mode: 'image' },
      { timeout: IMAGE_PROVIDER_TEST_TIMEOUT_MS }))
  }

  async testProvider(id: string, mode: ProviderTestMode = 'models') {
    try {
      return unwrap(await apiClient.post<Envelope<ProviderTestResult>>(API_ENDPOINTS.providerTest(encodeURIComponent(id)), { mode },
        { timeout: PROVIDER_TEST_TIMEOUT_MS }))
    } catch (error) {
      console.error('Failed to test provider:', error)
      throw error
    }
  }

  // 本地存储相关
  saveToLocalStorage(key: string, value: any) {
    try {
      localStorage.setItem(`stella_${key}`, JSON.stringify(withoutSecrets(value)))
    } catch (error) {
      console.error('Failed to save to localStorage:', error)
    }
  }

  getFromLocalStorage<T = any>(key: string, defaultValue?: T): T | null {
    try {
      const item = localStorage.getItem(`stella_${key}`)
      if (!item) return defaultValue || null
      const value = withoutSecrets(JSON.parse(item))
      localStorage.setItem(`stella_${key}`, JSON.stringify(value))
      return value
    } catch (error) {
      console.error('Failed to get from localStorage:', error)
      return defaultValue || null
    }
  }

  removeFromLocalStorage(key: string) {
    try {
      localStorage.removeItem(`stella_${key}`)
    } catch (error) {
      console.error('Failed to remove from localStorage:', error)
    }
  }

  clearLocalStorage() {
    try {
      const keys = Object.keys(localStorage)
      keys.forEach(key => {
        if (key.startsWith('stella_')) {
          localStorage.removeItem(key)
        }
      })
    } catch (error) {
      console.error('Failed to clear localStorage:', error)
    }
  }

  // ---------------------------------------------------------------- 设置页（F8）：失败照常抛出，由页面显示错误

  async getPreferences(signal?: AbortSignal): Promise<PreferencesSnapshot> {
    const data = unwrap(await apiClient.get<Envelope<Record<string, unknown>>>(API_ENDPOINTS.settings, { signal }))
    return {
      connection: parseConnection(data.api),
      advanced: parseAdvanced(data.advanced),
      advancedStatus: parseAdvancedStatus(data.advanced_status)
    }
  }

  /** 密钥不在这里提交：由桌面宿主管理，后端只接受空字符串 */
  async saveConnection(patch: Pick<ConnectionSettings, 'baseUrl' | 'timeout' | 'retryAttempts'>) {
    const data = unwrap(await apiClient.post<Envelope<Record<string, unknown>>>(API_ENDPOINTS.settingsApi, patch))
    return { connection: parseConnection(data), outcome: parseOutcome(data) }
  }

  /** 只提交高级设置，不带 providers（供应商归供应商中心） */
  async saveAdvanced(patch: Partial<AdvancedSettings>) {
    const data = unwrap(await apiClient.post<Envelope<Record<string, unknown>>>(API_ENDPOINTS.settingsUpdate, { advanced: patch }))
    return {
      advanced: parseAdvanced(data.advanced),
      advancedStatus: parseAdvancedStatus(data.advanced_status),
      outcome: parseOutcome(data)
    }
  }
}

export const settingsService = new SettingsService()
