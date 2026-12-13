/**
 * 角色注册表与切换伴侣（N2 契约，规划 §5.2 / §5.3）。
 *
 * - 注册表是角色名称、版本、素材的唯一来源；取代原来写死的 config/roleAssets 映射（审计 F9）。
 * - 切换伴侣走后台任务：202 + job_id，轮询 `stage_label` 直接显示，不在前端拼阶段文案（审查记录 §4 第 5 条）。
 *   刷新页面后从 system/state 的 current_task 续上轮询（契约 §7）。
 * - 素材要带鉴权头，用 Blob 取成 object URL；读不到时为 null，界面显示名字首字。
 */

import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'
import { API_PREFIX } from '@/api/client'
import { requestFailure, type RequestFailure } from '@/api/response'
import { rolesService, type RegistryRole } from '@/api/roles'
import { systemService } from '@/api/system'
import { fetchApiBlob } from '@/api/transport'
import { pollJob, type JobPollError, type JobState } from '@/utils/jobs'

export interface RoleDisplay {
  roleId: string
  name: string
  avatar: string | null
}

export type ActivationPhase = 'idle' | 'running' | 'succeeded' | 'failed' | 'timeout'
export type AssetKind = 'avatar' | 'illustration'

/** 只有这两种状态能启用（契约 §5 第 1 步）；当前 active 再启用是重应用或 no-op */
export const ACTIVATABLE: RegistryRole['status'][] = ['inactive', 'active']

export const useRolesStore = defineStore('roles', () => {
  const items = ref<RegistryRole[]>([])
  const activeRoleId = ref<string | null>(null)
  const loading = ref(false)
  const loaded = ref(false)
  const error = ref<RequestFailure | null>(null)

  /** key = `${roleId}:${kind}`；undefined = 还没取，null = 没有或读取失败 */
  const assetUrls = reactive<Record<string, string | null | undefined>>({})
  /**
   * 每个缓存条目对应的注册表素材版本（url + updated_at；没有素材为 'none'）。
   * 注册表里的版本变了就重新取：上传或删除后，注册表重读可能晚于界面重新渲染，
   * 只按「有没有缓存」判断会把旧的「没有素材」永久缓存下来。
   */
  const assetStamps: Record<string, string> = {}

  function stampOf(roleId: string, kind: AssetKind) {
    const asset = byId.value.get(roleId)?.assets?.[kind]
    return asset ? `${asset.url}@${asset.updated_at ?? ''}` : 'none'
  }

  const activationPhase = ref<ActivationPhase>('idle')
  const activationTarget = ref<string | null>(null)
  const activationPrevious = ref<string | null>(null)
  const activationJob = ref<JobState | null>(null)
  const activationEstimate = ref<number | null>(null)
  const activationError = ref<RequestFailure | null>(null)

  /** 全站只有一个切换弹窗（挂在顶栏），角色库卡片、顶栏面板、控制台都通过它发起 */
  const switchDialogRoleId = ref<string | null>(null)
  const switchDialogOpen = ref(false)

  const byId = computed(() => new Map(items.value.map(role => [role.role_id, role])))
  const activatable = computed(() => items.value.filter(role => ACTIVATABLE.includes(role.status)))

  async function load() {
    loading.value = true
    try {
      const registry = await rolesService.listRegistry()
      items.value = registry.items
      activeRoleId.value = registry.active_role_id
      error.value = null
      loaded.value = true
    } catch (failure) {
      error.value = requestFailure(failure)
    } finally {
      loading.value = false
    }
  }

  function ensureLoaded() {
    if (!loaded.value && !loading.value) load()
  }

  async function loadAsset(roleId: string, kind: AssetKind) {
    const key = `${roleId}:${kind}`
    const asset = byId.value.get(roleId)?.assets?.[kind]
    const stamp = stampOf(roleId, kind)
    assetStamps[key] = stamp
    if (!asset) {
      const previous = assetUrls[key]
      if (previous) URL.revokeObjectURL(previous)
      assetUrls[key] = null
      return
    }
    // 首次取图时先占位，避免取图期间每次渲染都再发一次请求；换图时保留旧图直到新图到达
    if (assetUrls[key] === undefined) assetUrls[key] = null
    try {
      // 契约给的是带 /api 前缀的完整路径，transport 会再补一次前缀
      const path = asset.url.startsWith(API_PREFIX) ? asset.url.slice(API_PREFIX.length) : asset.url
      const { blob } = await fetchApiBlob(path)
      // 取图期间素材又变了：这次结果已过时，交给新的那次请求
      if (assetStamps[key] !== stamp) return
      const previous = assetUrls[key]
      if (previous) URL.revokeObjectURL(previous)
      assetUrls[key] = URL.createObjectURL(blob)
    } catch {
      // 素材读不到不算错误：界面退回名字首字或「立绘待配置」
      if (assetStamps[key] === stamp) assetUrls[key] = null
    }
  }

  /** 模板里直接用；首次访问时异步取素材，取到后响应式更新 */
  function assetUrl(roleId: string, kind: AssetKind): string | null {
    const key = `${roleId}:${kind}`
    if (loaded.value && (assetUrls[key] === undefined || assetStamps[key] !== stampOf(roleId, kind))) loadAsset(roleId, kind)
    return assetUrls[key] ?? null
  }

  /** 名称取注册表；注册表里没有（没加载完或已被清理）时显示 role_id，不猜名字 */
  function display(roleId: string): RoleDisplay {
    ensureLoaded()
    return { roleId, name: byId.value.get(roleId)?.name ?? roleId, avatar: assetUrl(roleId, 'avatar') }
  }

  function resetActivation() {
    if (activationPhase.value === 'running') return
    activationPhase.value = 'idle'
    activationTarget.value = null
    activationPrevious.value = null
    activationJob.value = null
    activationEstimate.value = null
    activationError.value = null
  }

  async function follow(jobId: string) {
    try {
      const final = await pollJob(signal => systemService.getJob(jobId, signal), {
        onProgress: job => { activationJob.value = job }
      })
      activationJob.value = final
      activationPhase.value = final.status === 'succeeded' ? 'succeeded' : 'failed'
    } catch (failure) {
      if ((failure as JobPollError).code === 'JOB_POLL_TIMEOUT') {
        activationPhase.value = 'timeout'
      } else {
        activationError.value = requestFailure(failure)
        activationPhase.value = 'failed'
      }
    }
    // 成败都重读：成功时 active 已变；回滚失败时后端不再报告任何运行中的角色
    await load()
    return activationPhase.value
  }

  /** 启用（切换伴侣）。同一时间只有一个任务；任务创建前的拒绝（409/422）记在 activationError */
  async function activate(roleId: string): Promise<ActivationPhase> {
    if (activationPhase.value === 'running') return activationPhase.value
    resetActivation()
    activationPhase.value = 'running'
    activationTarget.value = roleId
    activationPrevious.value = activeRoleId.value
    try {
      const accepted = await rolesService.activate(roleId)
      activationEstimate.value = accepted.estimated_seconds
      return await follow(accepted.job_id)
    } catch (failure) {
      activationError.value = requestFailure(failure)
      activationPhase.value = 'failed'
      return activationPhase.value
    }
  }

  /** 刷新后续上：system/state 里有进行中的切换任务时调用 */
  async function resume(task: JobState, targetRoleId: string | null) {
    if (activationPhase.value === 'running' || !task.job_id || task.kind !== 'role_activation') return
    resetActivation()
    activationPhase.value = 'running'
    activationTarget.value = targetRoleId
    activationPrevious.value = activeRoleId.value
    activationJob.value = task
    return follow(task.job_id)
  }

  function requestSwitch(roleId: string) {
    if (activationPhase.value !== 'running') resetActivation()
    switchDialogRoleId.value = roleId
    switchDialogOpen.value = true
  }

  /** 只关弹窗；任务状态等关闭动画结束（弹窗的 closed 事件）再清，否则淡出时会闪回确认页 */
  function closeSwitch() {
    if (activationPhase.value === 'running') return
    switchDialogOpen.value = false
  }

  function forgetAssets(roleId: string) {
    for (const kind of ['avatar', 'illustration'] as AssetKind[]) {
      const key = `${roleId}:${kind}`
      const url = assetUrls[key]
      if (url) URL.revokeObjectURL(url)
      delete assetUrls[key]
      delete assetStamps[key]
    }
  }

  return {
    items,
    activeRoleId,
    loading,
    loaded,
    error,
    byId,
    activatable,
    activationPhase,
    activationTarget,
    activationPrevious,
    activationJob,
    activationEstimate,
    activationError,
    switchDialogRoleId,
    switchDialogOpen,
    load,
    ensureLoaded,
    assetUrl,
    display,
    activate,
    resume,
    resetActivation,
    requestSwitch,
    closeSwitch,
    forgetAssets
  }
})
