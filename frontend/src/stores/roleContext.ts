/**
 * Role Context（查看中的角色）状态管理
 *
 * D24（v1.1.8，同一个人只有一份记忆）起，同一角色下私聊、群聊的数据合在一个范围里，范围对前端消失：
 * 上下文只有 `role_id`，请求不再带 `scope_id`（后端省略即 `wechatauto`）。两个角色之间仍互不可见（N2）。
 *
 * 正式运行时由 Tauri 宿主绑定运行中的伴侣；开发者面板可以手动选择。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { memoryService } from '@/api/memory'
import { contactsService } from '@/api/contacts'

const STORAGE_KEY = 'stella.dev.role_context'

export interface RoleContext {
  role_id: string
}

/** 只认 `{role_id}`；v1.1.7 及以前存下的 `{role_id, scope_id}` 去掉范围后照用 */
function parseStored(raw: string | null): RoleContext | null {
  if (!raw) return null
  try {
    const value = JSON.parse(raw) as { role_id?: unknown }
    return typeof value?.role_id === 'string' && value.role_id.trim() ? { role_id: value.role_id.trim() } : null
  } catch {
    // 无效 JSON 当作没有选过
    return null
  }
}

export const useRoleContextStore = defineStore('roleContext', () => {
  // 从 sessionStorage 读取（仅开发者面板写入，不是持久化配置）
  let initial = parseStored(sessionStorage.getItem(STORAGE_KEY))
  const context = ref<RoleContext | null>(initial)

  /** 角色是否已确定；未确定时依赖它的模块必须显示空状态 */
  const hasContext = computed(() => Boolean(context.value?.role_id?.trim()))

  /** 供 UI 展示用；未设置时给出明确文案 */
  const contextLabel = computed(() => context.value?.role_id || '未设置')

  function applyContext(value: RoleContext | null) {
    if (value && !value.role_id?.trim()) {
      throw new Error('role_id 不能为空')
    }
    context.value = value ? { role_id: value.role_id.trim() } : null
    if (context.value) {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(context.value))
    } else {
      sessionStorage.removeItem(STORAGE_KEY)
    }
    // service 层保存同一份上下文，避免各处重复传参
    memoryService.setRoleContext(context.value)
    contactsService.setRoleContext(context.value)
  }

  function setContext(value: RoleContext) {
    applyContext(value)
  }

  function clearContext() {
    applyContext(null)
  }

  /** 恢复上次选择（应用启动时调用一次） */
  function restore() {
    applyContext(context.value)
  }

  return {
    context,
    hasContext,
    contextLabel,
    setContext,
    clearContext,
    restore
  }
})
