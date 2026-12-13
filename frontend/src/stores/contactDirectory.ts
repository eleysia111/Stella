/**
 * 联系人名录：entity_id -> 身份（显示名、头像）的只读缓存（D25 契约）。
 *
 * 记忆时间轴、情景抽屉、认知页只拿得到 entity_ids（如 wxid_alisa_lin），直接打印对用户没有意义。
 * 联系人目录 store 是服务端分页的，时间轴里出现的联系人未必在当前页，
 * 所以这里单独按角色拉一次 /v1/contacts/list 建映射；记忆条目自带的 `entities`、信念的 `subject`
 * 也经 absorb 并进来，保证全站同一个人只有一个名字。
 *
 * 只读、不参与任何写入。显示名由后端按 D25 §2.1 解析好，这里不猜；名录里没有的 ID
 * 按契约第 4 级的写法显示脱敏 ID（`微信用户 ··ab12`），不把 wxid 当名字。
 * 头像要带鉴权头，用 Blob 取成 object URL；读不到（含 404 CONTACT_AVATAR_NOT_FOUND）不算错误，界面退回首字色块。
 */
import { defineStore } from 'pinia'
import { reactive, ref, watch } from 'vue'
import { API_PREFIX } from '@/api/client'
import {
  contactIdentityOf,
  contactsService,
  maskedContactName,
  type ContactIdentity
} from '@/api/contacts'
import { isCanceled } from '@/api/response'
import { fetchApiBlob } from '@/api/transport'
import { useRoleContextStore } from './roleContext'

export const useContactDirectoryStore = defineStore('contactDirectory', () => {
  const roleContextStore = useRoleContextStore()
  /** entity_id -> 身份 */
  const identities = ref<Record<string, ContactIdentity>>({})
  /** 名录里所有联系人的 entity_id，按后端顺序；时间轴的「联系人」筛选用 */
  const ids = ref<string[]>([])
  const loading = ref(false)
  /** 本次角色是否已尝试加载过，避免每个时间轴条目都触发一次请求 */
  const loaded = ref(false)

  /** key = 头像 url + updated_at；undefined = 还没取，null = 没有或读取失败 */
  const avatarUrls = reactive<Record<string, string | null | undefined>>({})

  let generation = 0
  let abort: AbortController | null = null

  function releaseAvatars() {
    for (const key of Object.keys(avatarUrls)) {
      const url = avatarUrls[key]
      if (url) URL.revokeObjectURL(url)
      delete avatarUrls[key]
    }
  }

  function reset() {
    generation++
    abort?.abort()
    abort = null
    identities.value = {}
    ids.value = []
    releaseAvatars()
    loading.value = false
    loaded.value = false
  }
  watch(() => roleContextStore.context, reset, { flush: 'sync' })

  /**
   * 并入已读到的身份块：联系人页分页读完整份关系列表时、记忆条目带 `entities` 时、信念带 `subject` 时都交给这里。
   * `listed` 为 true 表示这些行来自联系人列表本身，会进入筛选选项 `ids`。
   */
  function absorb(rows: ReadonlyArray<unknown>, listed = false) {
    let next: Record<string, ContactIdentity> | null = null
    const nextIds = listed ? new Set(ids.value) : null
    for (const row of rows) {
      const identity = contactIdentityOf(row as Record<string, unknown> | null | undefined)
      if (!identity) continue
      nextIds?.add(identity.entity_id)
      const known = identities.value[identity.entity_id]
      if (known
        && known.display_name === identity.display_name
        && known.display_name_source === identity.display_name_source
        && known.kind === identity.kind
        && known.avatar?.url === identity.avatar?.url
        && known.avatar?.updated_at === identity.avatar?.updated_at) continue
      next ??= { ...identities.value }
      next[identity.entity_id] = identity
    }
    if (next) identities.value = next
    if (nextIds && nextIds.size !== ids.value.length) ids.value = [...nextIds]
  }

  async function load() {
    const context = roleContextStore.context
    if (!context || loading.value || loaded.value) return
    const request = ++generation
    const controller = (abort = new AbortController())
    loading.value = true
    try {
      const result = await contactsService.getRelationshipList(context.role_id, 0, controller.signal)
      if (request !== generation || context.role_id !== roleContextStore.context?.role_id) return
      absorb(result.contacts ?? [], true)
      loaded.value = true
    } catch (failure) {
      // 名录只是展示增强：解析不到就退回脱敏 ID，不打断时间轴本身
      if (request === generation && !isCanceled(failure)) loaded.value = true
    } finally {
      if (request === generation) loading.value = false
    }
  }

  function identity(entityId: string): ContactIdentity | null {
    return identities.value[entityId] ?? null
  }

  /** 解析单个 entity_id；名录里没有时给脱敏 ID，永远不返回 wxid 原值 */
  function displayName(entityId: string): string {
    return identities.value[entityId]?.display_name ?? maskedContactName(entityId)
  }

  /** 只有脱敏 ID、没有真名（名录里没有也算） */
  function isMasked(entityId: string): boolean {
    const found = identities.value[entityId]
    return !found || found.display_name_source === 'masked_id'
  }

  async function fetchAvatar(key: string, url: string, request: number) {
    try {
      // 契约给的是带 /api 前缀的完整路径，transport 会再补一次前缀
      const path = url.startsWith(`${API_PREFIX}/`) ? url.slice(API_PREFIX.length) : url
      const { blob } = await fetchApiBlob(path)
      if (request !== generation) return
      avatarUrls[key] = URL.createObjectURL(blob)
    } catch {
      // 头像只是展示增强：404 CONTACT_AVATAR_NOT_FOUND 或读不到都退回首字色块（D25 §7）
      if (request === generation) avatarUrls[key] = null
    }
  }

  /** 模板里直接用；首次访问时异步取头像，取到后响应式更新；没有头像返回 null */
  function avatarSrc(entityId: string): string | null {
    const avatar = identities.value[entityId]?.avatar
    if (!avatar) return null
    const key = `${avatar.url}#${avatar.updated_at ?? ''}`
    const cached = avatarUrls[key]
    if (cached === undefined) {
      // 先占位，避免取图期间每次渲染都再发一次请求
      avatarUrls[key] = null
      void fetchAvatar(key, avatar.url, generation)
      return null
    }
    return cached
  }

  return { identities, ids, loading, loaded, load, reset, absorb, identity, displayName, isMasked, avatarSrc }
})
