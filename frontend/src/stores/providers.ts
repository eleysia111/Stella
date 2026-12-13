/**
 * 供应商中心 Store（规划 §5.9；契约见返工文档 R2 / R3 / N1）。
 *
 * 列表以后端为准，每次写操作之后重新拉取，不在前端合并字段：
 * active、last_tests、apiKeyConfigured 都由后端给出。密钥只写不读，这里从不保存密钥原文。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import {
  providerKindOf,
  settingsService,
  type ActiveProviderResult,
  type AppliedState,
  type ProviderConfig,
  type ProviderInput,
  type ProviderPatch
} from '@/api/settings'
import { requestFailure, type RequestFailure } from '@/api/response'

/** 写操作之后需要在页面顶部说明的生效状态 */
export interface ApplyNotice {
  kind: 'activated' | 'saved'
  providerId: string
  requiresRestart: boolean
}

export const useProvidersStore = defineStore('providers', () => {
  const items = ref<ProviderConfig[]>([])
  const loaded = ref(false)
  const loading = ref(false)
  const loadError = ref<RequestFailure | null>(null)
  const notice = ref<ApplyNotice | null>(null)

  // 对话和生图各有一个使用中（N12 §2）
  const active = computed(() => items.value.find(item => item.active === true && providerKindOf(item) === 'chat') ?? null)
  const activeImage = computed(() => items.value.find(item => item.active === true && providerKindOf(item) === 'image') ?? null)

  async function load() {
    loading.value = true
    try {
      items.value = await settingsService.listProviders()
      loadError.value = null
      loaded.value = true
    } catch (error) {
      loadError.value = requestFailure(error)
    } finally {
      loading.value = false
    }
  }

  /** 静默刷新：测试之后取回后端写好的 last_tests；失败不覆盖已有列表 */
  async function refresh() {
    try {
      items.value = await settingsService.listProviders()
      loadError.value = null
    } catch (error) {
      console.error('Failed to refresh providers after write:', requestFailure(error))
    }
  }

  function noteApplied(kind: ApplyNotice['kind'], providerId: string, state: Partial<AppliedState>) {
    // 已生效不标注（与设置页 §5.7 一致）；只有后端说要重启才提示
    notice.value = state.requires_restart === true ? { kind, providerId, requiresRestart: true } : null
  }

  async function create(input: ProviderInput) {
    const saved = await settingsService.createProvider(input)
    await refresh()
    return saved
  }

  async function update(id: string, patch: ProviderPatch) {
    const saved = await settingsService.patchProvider(id, patch)
    noteApplied('saved', id, saved)
    await refresh()
    return saved
  }

  async function remove(id: string) {
    await settingsService.removeProvider(id)
    if (notice.value?.providerId === id) notice.value = null
    await refresh()
  }

  async function activate(id: string): Promise<ActiveProviderResult> {
    // 对话和生图各走各的接口（N12 §2 / K19a）
    const item = items.value.find(provider => provider.id === id)
    const result = providerKindOf(item) === 'image' ? await settingsService.setActiveImageProvider(id) : await settingsService.setActiveProvider(id)
    noteApplied('activated', id, result)
    await refresh()
    return result
  }

  async function clearActiveImage() {
    await settingsService.clearActiveImageProvider()
    await refresh()
  }

  return { items, loaded, loading, loadError, notice, active, activeImage, clearActiveImage, load, refresh, create, update, remove, activate }
})
