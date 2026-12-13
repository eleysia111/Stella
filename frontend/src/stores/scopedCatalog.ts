import { watch, type Ref } from 'vue'
import { useRoleContextStore, type RoleContext } from './roleContext'
import { failureText, isCanceled } from '@/api/response'

export interface CatalogState<T> {
  items: Ref<T[]>
  currentPage: Ref<number>
  pageSize: Ref<number>
  totalCount: Ref<number>
  isLoading: Ref<boolean>
  isSaving: Ref<boolean>
  error: Ref<string | null>
}

/**
 * 服务端页是唯一分页来源；role context 清除时同步让所有在途结果失效。
 * 状态 ref 由 store 自行声明，避免 Pinia 对 composable 返回值的解包差异。
 */
export function useCatalogActions<T>(
  state: CatalogState<T>,
  read: (context: RoleContext, page: number, size: number, signal: AbortSignal) => Promise<{ data: T[]; total: number }>
) {
  const roleContextStore = useRoleContextStore()
  let generation = 0
  let controller: AbortController | null = null

  function clear() {
    generation++
    controller?.abort()
    controller = null
    state.items.value = []
    state.totalCount.value = 0
    state.currentPage.value = 1
    state.isLoading.value = false
    state.isSaving.value = false
    state.error.value = null
  }
  watch(() => roleContextStore.context, clear, { flush: 'sync' })

  async function load() {
    controller?.abort()
    const request = ++generation
    const context = roleContextStore.context
    state.items.value = []
    state.error.value = null
    if (!context) { clear(); return }
    const abort = controller = new AbortController()
    state.isLoading.value = true
    try {
      const result = await read(context, state.currentPage.value, state.pageSize.value, abort.signal)
      if (request !== generation || context.role_id !== roleContextStore.context?.role_id) return
      state.items.value = result.data
      state.totalCount.value = result.total
      const lastPage = Math.max(1, Math.ceil(result.total / state.pageSize.value))
      if (state.currentPage.value > lastPage) {
        state.currentPage.value = lastPage
        await load()
      }
    } catch (failure) {
      if (request === generation && !isCanceled(failure)) state.error.value = failureText(failure)
    } finally {
      if (request === generation) state.isLoading.value = false
    }
  }

  async function mutate(action: (context: RoleContext) => Promise<unknown>) {
    const context = roleContextStore.context
    if (!context) throw new Error('role_id must be selected before accessing role data')
    const request = generation
    state.isSaving.value = true
    state.error.value = null
    try {
      await action(context)
      if (context.role_id !== roleContextStore.context?.role_id || request !== generation) {
        throw Object.assign(new Error('Context changed during mutation'), { code: 'ERR_CANCELED' })
      }
      await load()
    } catch (failure) {
      if (context.role_id === roleContextStore.context?.role_id && !isCanceled(failure)) state.error.value = failureText(failure)
      throw failure
    } finally {
      if (context.role_id === roleContextStore.context?.role_id) state.isSaving.value = false
    }
  }

  return { load, mutate, clear }
}
