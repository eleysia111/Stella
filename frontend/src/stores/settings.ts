/**
 * 设置状态管理 Store
 */

import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { settingsService, ApiConfig, ProviderConfig, AdvancedSettings } from '@/api/settings'

export const useSettingsStore = defineStore('settings', () => {
  // 状态
  const apiConfig = ref<ApiConfig>({
    baseUrl: 'http://localhost:8765/api',
    apiKey: '',
    timeout: 30000,
    retryAttempts: 3
  })

  const providers = ref<ProviderConfig[]>([])
  const advancedSettings = ref<AdvancedSettings>({
    logLevel: 'info',
    enableCache: true,
    cacheTTL: 3600,
    enableMetrics: true,
    autoBackup: true
  })

  const isLoading = ref(false)
  const isSaving = ref(false)
  const error = ref<string | null>(null)
  const success = ref<string | null>(null)

  // 计算属性
  const isConfigValid = computed(() => {
    // 鉴权 key 由桌面宿主管理；非空输入既不可写入，也不得保存进本地缓存。
    return Boolean(apiConfig.value.baseUrl && !apiConfig.value.apiKey && apiConfig.value.timeout > 0)
  })

  const enabledProviders = computed(() => {
    return providers.value.filter(p => p.enabled)
  })

  const providerCount = computed(() => providers.value.length)

  // 方法
  const loadSettings = async () => {
    isLoading.value = true
    error.value = null
    try {
      // 尝试从服务器获取设置，如果失败则使用本地存储
      const remoteSettings = await settingsService.getSettings()

      if (remoteSettings) {
        if (remoteSettings.api) apiConfig.value = remoteSettings.api
        if (remoteSettings.providers) providers.value = remoteSettings.providers
        if (remoteSettings.advanced) advancedSettings.value = remoteSettings.advanced
      } else {
        // 从本地存储加载
        loadFromLocalStorage()
      }
    } catch (err) {
      console.error('Failed to load settings:', err)
      loadFromLocalStorage()
    } finally {
      isLoading.value = false
    }
  }

  const saveSettings = async () => {
    if (!isConfigValid.value) {
      error.value = 'API 配置不完整，请检查所有必填项'
      return
    }

    isSaving.value = true
    error.value = null
    success.value = null

    try {
      await settingsService.updateSettings({
        api: apiConfig.value,
        providers: providers.value,
        advanced: advancedSettings.value
      })

      // 同时保存到本地存储
      saveToLocalStorage()
      success.value = '设置已保存'

      // 3 秒后清除成功消息
      setTimeout(() => {
        success.value = null
      }, 3000)
    } catch (err) {
      error.value = '保存设置失败，请重试'
      console.error('Failed to save settings:', err)
    } finally {
      isSaving.value = false
    }
  }

  const updateApiConfig = (config: Partial<ApiConfig>) => {
    apiConfig.value = { ...apiConfig.value, ...config }
  }

  const addProvider = (provider: ProviderConfig) => {
    providers.value.push(provider)
  }

  const updateProvider = (id: string, provider: Partial<ProviderConfig>) => {
    const index = providers.value.findIndex(p => p.id === id)
    if (index !== -1) {
      providers.value[index] = { ...providers.value[index], ...provider }
    }
  }

  const deleteProvider = (id: string) => {
    const index = providers.value.findIndex(p => p.id === id)
    if (index !== -1) {
      providers.value.splice(index, 1)
    }
  }

  const toggleProvider = (id: string) => {
    const provider = providers.value.find(p => p.id === id)
    if (provider) {
      provider.enabled = !provider.enabled
    }
  }

  const testProvider = async (id: string) => {
    try {
      const result = await settingsService.testProvider(id)
      success.value = '提供商连接测试成功！'
      return result
    } catch (err) {
      error.value = '提供商连接测试失败'
      throw err
    }
  }

  const resetToDefaults = () => {
    apiConfig.value = {
      baseUrl: 'http://localhost:8765/api',
      apiKey: '',
      timeout: 30000,
      retryAttempts: 3
    }
    providers.value = []
    advancedSettings.value = {
      logLevel: 'info',
      enableCache: true,
      cacheTTL: 3600,
      enableMetrics: true,
      autoBackup: true
    }
    error.value = null
    success.value = '已重置为默认值'
  }

  const saveToLocalStorage = () => {
    settingsService.saveToLocalStorage('api_config', apiConfig.value)
    // 供应商由后端保存，不再写进 localStorage（规划 §5.9）；旧数据由供应商中心一次性迁移
    settingsService.saveToLocalStorage('advanced_settings', advancedSettings.value)
  }

  const loadFromLocalStorage = () => {
    const savedApiConfig = settingsService.getFromLocalStorage<ApiConfig>('api_config')
    const savedProviders = settingsService.getFromLocalStorage<ProviderConfig[]>('providers')
    const savedAdvanced = settingsService.getFromLocalStorage<AdvancedSettings>('advanced_settings')

    if (savedApiConfig) apiConfig.value = savedApiConfig
    if (savedProviders) providers.value = savedProviders
    if (savedAdvanced) advancedSettings.value = savedAdvanced
  }

  const clearError = () => {
    error.value = null
  }

  const clearSuccess = () => {
    success.value = null
  }

  return {
    apiConfig,
    providers,
    advancedSettings,
    isLoading,
    isSaving,
    error,
    success,
    isConfigValid,
    enabledProviders,
    providerCount,
    loadSettings,
    saveSettings,
    updateApiConfig,
    addProvider,
    updateProvider,
    deleteProvider,
    toggleProvider,
    testProvider,
    resetToDefaults,
    saveToLocalStorage,
    loadFromLocalStorage,
    clearError,
    clearSuccess
  }
})
