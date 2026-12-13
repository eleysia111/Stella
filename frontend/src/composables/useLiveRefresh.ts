import { onBeforeUnmount, watch } from 'vue'
import { useRoleContextStore } from '@/stores/roleContext'
import { useLiveEventsStore } from '@/stores/liveEvents'
import { eventMatches, type ChannelEvent, type LiveResource } from '@/utils/channelEvents'

/**
 * 页面订阅事件流：查看中的角色与范围收到这些种类的事件时，安静地重读对应数据（N8 §6、V1.1-PLAN §6.3 G4）。
 *
 * - 只按查看中的角色过滤（D24 起事件帧的 scope_id 只表示私聊还是群聊，不用来过滤）；不看 active role
 * - 同一种数据短时间内的多条事件合并成一次重读，避免一轮对话触发一串请求
 * - 游标过期或断线重连后，所有订阅的数据各重读一次
 */
export function useLiveRefresh(
  handlers: Partial<Record<LiveResource, () => void>>,
  options: { debounceMs?: number } = {}
) {
  const roleContextStore = useRoleContextStore()
  const liveEvents = useLiveEventsStore()
  const resources = Object.keys(handlers) as LiveResource[]
  const debounceMs = options.debounceMs ?? 600
  const timers = new Map<LiveResource, ReturnType<typeof setTimeout>>()
  let unsubscribe: (() => void) | null = null

  function schedule(resource: LiveResource) {
    clearTimeout(timers.get(resource))
    timers.set(resource, setTimeout(() => {
      timers.delete(resource)
      handlers[resource]?.()
    }, debounceMs))
  }

  function onEvent(event: ChannelEvent, affected: LiveResource[]) {
    const context = roleContextStore.context
    if (!context || !eventMatches(event, context.role_id)) return
    for (const resource of affected) if (resource in handlers) schedule(resource)
  }

  function stop() {
    unsubscribe?.()
    unsubscribe = null
    for (const timer of timers.values()) clearTimeout(timer)
    timers.clear()
  }

  watch(
    () => roleContextStore.context?.role_id ?? null,
    roleId => {
      stop()
      if (!roleId) return
      unsubscribe = liveEvents.subscribe(roleId, {
        resources,
        onEvent,
        onResync: () => resources.forEach(schedule)
      })
    },
    { immediate: true }
  )

  onBeforeUnmount(stop)
}
