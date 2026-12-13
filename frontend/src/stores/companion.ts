/**
 * 「运行中的伴侣」与「查看中的角色」（规划 §5.2）。
 *
 * - 查看中的角色 = roleContext store 的 role_id：记忆、社交、认知各页按它取数据（N2 角色隔离；D24 起没有范围）。
 * - 运行中的伴侣 = 后端 `GET /v1/roles/contexts` 的 `active_role_id`（返工文档 N2）。
 *   后端没给这个字段时是 undefined，界面显示「未知」，不能拿查看中的角色冒充。
 *
 * 切换运行中的伴侣（`POST /v1/roles/{id}/activate`）受 AGENTS.md 硬门禁约束：
 * N2 契约经用户验收前不实现，这里只提供只读状态。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { rolesService, type RoleContextBinding } from '@/api/roles'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useRolesStore, type RoleDisplay } from './roles'
import { useRoleContextStore } from './roleContext'

export type { RoleDisplay }

/** 名称与头像来自角色注册表（N2）；原来写死的 config/roleAssets 映射已删除（审计 F9） */
export function roleDisplay(roleId: string): RoleDisplay {
  return useRolesStore().display(roleId)
}

export const useCompanionStore = defineStore('companion', () => {
  const roleContextStore = useRoleContextStore()

  const contexts = ref<RoleContextBinding[]>([])
  const activeRoleId = ref<string | null | undefined>(undefined)
  const loading = ref(false)
  const loaded = ref(false)
  const error = ref<RequestFailure | null>(null)

  const viewingRoleId = computed(() => roleContextStore.context?.role_id ?? null)

  /** 只有后端明确给出运行中的伴侣、且与查看中的不同，才算「在看别人」 */
  const isViewingOther = computed(
    () => typeof activeRoleId.value === 'string' && viewingRoleId.value !== null && viewingRoleId.value !== activeRoleId.value
  )

  /** 已读过一次后再读（打开切换器、导入完成后）不显示加载态，避免列表闪一下 */
  async function load() {
    loading.value = !loaded.value
    error.value = null
    try {
      const snapshot = await rolesService.getContextsSnapshot()
      contexts.value = snapshot.items
      activeRoleId.value = snapshot.activeRoleId
      loaded.value = true
    } catch (failure) {
      error.value = requestFailure(failure)
    } finally {
      loading.value = false
    }
  }

  function isRegistered(roleId: string) {
    return contexts.value.some(item => item.role_id === roleId)
  }

  /** 切换查看中的角色；只能切到已登记的角色（D24 起只按角色选，没有范围） */
  function view(roleId: string) {
    if (!isRegistered(roleId)) throw new Error(`角色 "${roleId}" 没有登记`)
    roleContextStore.setContext({ role_id: roleId })
  }

  /** 回到运行中的伴侣；不知道运行中的是谁时返回 false */
  function viewActive(): boolean {
    if (typeof activeRoleId.value !== 'string' || !isRegistered(activeRoleId.value)) return false
    view(activeRoleId.value)
    return true
  }

  return { contexts, activeRoleId, viewingRoleId, isViewingOther, loading, loaded, error, load, isRegistered, view, viewActive }
})
