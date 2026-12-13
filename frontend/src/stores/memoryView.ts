import { defineStore } from 'pinia'
import { computed, ref, watch } from 'vue'
import { memoryService, Episode, EpisodeParams, Evidence, Memory, MemoryTrace } from '@/api/memory'
import { failureText, isCanceled } from '@/api/response'
import { useRoleContextStore } from './roleContext'

export const useMemoryViewStore = defineStore('memoryView', () => {
  const roleContextStore = useRoleContextStore()
  const episodes = ref<Episode[]>([])
  const filters = ref<Omit<EpisodeParams, 'role_id' | 'before' | 'limit'>>({ include_dormant: false })
  const nextCursor = ref<string | null>(null)
  const started = ref(false)
  const totalEstimate = ref(0)
  const loading = ref(false)
  const error = ref<string | null>(null)
  const selected = ref<Episode | null>(null)
  const tab = ref('narrative')
  const evidence = ref<Evidence[]>([])
  const evidenceTotal = ref(0)
  const evidenceOffset = ref(0)
  const evidenceStarted = ref(false)
  const evidenceLoading = ref(false)
  const evidenceError = ref<string | null>(null)
  const cognition = ref<Memory[]>([])
  const cognitionLoading = ref(false)
  const cognitionError = ref<string | null>(null)
  const checked = ref(0)
  const directoryRead = ref(0)
  const directoryTotal = ref(0)
  const directoryDone = ref(false)
  const unresolved = ref<Record<string, string>>({})
  const trace = ref<MemoryTrace | null>(null)
  const traceLoading = ref(false)
  const traceError = ref<string | null>(null)
  const traceId = ref<string | null>(null)
  let listGeneration = 0
  let detailGeneration = 0
  let traceGeneration = 0
  let listAbort: AbortController | null = null
  let evidenceAbort: AbortController | null = null
  let cognitionAbort: AbortController | null = null
  let traceAbort: AbortController | null = null
  let directoryPage = 1
  let pending: Memory[] = []
  const pendingCount = ref(0)
  const traceCache = new Map<string, MemoryTrace>()
  const known = new Map<string, Memory>()
  const cognitionComplete = computed(() => directoryDone.value && !pendingCount.value && !Object.keys(unresolved.value).length && !cognitionLoading.value)
  const hasMore = computed(() => !started.value || nextCursor.value !== null)

  function setPending(next: Memory[]) {
    pending = next
    pendingCount.value = next.length
  }

  function closeTrace() {
    traceGeneration++
    traceAbort?.abort()
    trace.value = null; traceId.value = null; traceLoading.value = false; traceError.value = null
  }
  function cancelCognition() { cognitionAbort?.abort() }
  function closeDetail() {
    detailGeneration++
    evidenceAbort?.abort(); cognitionAbort?.abort(); closeTrace()
    selected.value = null; tab.value = 'narrative'
    evidence.value = []; evidenceTotal.value = 0; evidenceOffset.value = 0; evidenceStarted.value = false
    evidenceLoading.value = false; evidenceError.value = null
    cognition.value = []; cognitionLoading.value = false; cognitionError.value = null
    checked.value = 0; directoryRead.value = 0; directoryTotal.value = 0; directoryDone.value = false
    unresolved.value = {}; directoryPage = 1; setPending([]); known.clear()
  }
  function reset() {
    listGeneration++; listAbort?.abort(); closeDetail(); traceCache.clear()
    episodes.value = []; nextCursor.value = null; started.value = false; totalEstimate.value = 0
    loading.value = false; error.value = null
  }
  watch(() => roleContextStore.context, reset, { flush: 'sync' })

  async function loadMore() {
    const context = roleContextStore.context
    if (!context || loading.value || !hasMore.value) return
    const request = listGeneration
    const before = started.value ? nextCursor.value ?? undefined : undefined
    const abort = listAbort = new AbortController()
    loading.value = true; error.value = null
    try {
      const result = await memoryService.getEpisodes({
        ...filters.value,
        role_id: context.role_id,
        before,
        limit: 20
      }, abort.signal)
      if (request !== listGeneration || context.role_id !== roleContextStore.context?.role_id) return
      const ids = new Set(episodes.value.map(item => item.id))
      episodes.value.push(...result.items.filter(item => !ids.has(item.id) && Boolean(ids.add(item.id))))
      nextCursor.value = result.next_cursor
      totalEstimate.value = result.total_estimate
      started.value = true
    } catch (failure) {
      if (request === listGeneration && !isCanceled(failure)) error.value = failureText(failure)
    } finally { if (request === listGeneration) loading.value = false }
  }
  async function applyFilters(value: typeof filters.value) {
    filters.value = { ...value }; reset(); await loadMore()
  }
  function selectEpisode(value: Episode) { closeDetail(); selected.value = value }

  /**
   * 星图下钻：节点只携带 ConstellationNode 字段，没有 episode 列表上下文里的
   * evidence_count / promoted_semantic_count。这里显式置 null，界面显示「未提供」，
   * 不编造计数。证据仍按 episode id 正常拉取。
   */
  function openEpisodeById(node: {
    id: string
    label: string
    occurred_at: string
    entity_ids: string[]
    importance: number
    retention_score: number | null
    retention: Episode['retention']
    dormant: boolean
  }) {
    selectEpisode({
      id: node.id,
      summary: node.label,
      narrative: null,
      narrative_kind: 'unavailable',
      occurred_at: node.occurred_at,
      entity_ids: node.entity_ids,
      importance: node.importance,
      retention_score: node.retention_score,
      dormant: node.dormant,
      evidence_count: null,
      promoted_semantic_count: null,
      retention: node.retention
    })
  }

  async function loadEvidence() {
    const context = roleContextStore.context
    const episode = selected.value
    if (!context || !episode || evidenceLoading.value || (evidenceStarted.value && evidenceOffset.value >= evidenceTotal.value)) return
    const request = detailGeneration
    const abort = evidenceAbort = new AbortController()
    evidenceLoading.value = true; evidenceError.value = null
    try {
      const result = await memoryService.getEpisodeEvidence(episode.id, context.role_id, evidenceOffset.value, abort.signal)
      if (request !== detailGeneration || context.role_id !== roleContextStore.context?.role_id) return
      const ids = new Set(evidence.value.map(item => item.id))
      evidence.value.push(...result.items.filter(item => !ids.has(item.id) && Boolean(ids.add(item.id))))
      evidenceTotal.value = result.total
      evidenceOffset.value = result.offset + result.count
      evidenceStarted.value = true
      if (result.count === 0 && evidenceOffset.value < result.total) evidenceError.value = '证据分页未前进，请重试。'
    } catch (failure) {
      if (request === detailGeneration && !isCanceled(failure)) evidenceError.value = failureText(failure)
    } finally { if (request === detailGeneration) evidenceLoading.value = false }
  }

  async function scanCognition(retry = false) {
    const context = roleContextStore.context
    const episode = selected.value
    if (!context || !episode || cognitionLoading.value) return
    const request = detailGeneration
    const abort = cognitionAbort = new AbortController()
    const current = () => request === detailGeneration && context.role_id === roleContextStore.context?.role_id && !abort.signal.aborted
    cognitionLoading.value = true; cognitionError.value = null
    if (retry) {
      const ids = new Set(pending.map(item => item.id))
      for (const id of Object.keys(unresolved.value)) {
        const item = known.get(id)
        if (item && !ids.has(id)) pending.push(item)
      }
      setPending(pending)
    }
    try {
      if (!pending.length && !directoryDone.value) {
        if (directoryPage > 10000) { cognitionError.value = '达到 API 目录分页上限，尚未核查完整。'; return }
        const page = await memoryService.getMemoryList({ role_id: context.role_id, page: directoryPage, pageSize: 20, retention: 'long', include_dormant: true }, abort.signal)
        if (!current()) return
        directoryTotal.value = page.total
        directoryRead.value += page.data.length
        directoryPage++
        directoryDone.value = directoryRead.value >= page.total
        setPending(page.data.filter(item => item.layer === 'semantic' && !known.has(item.id)))
        for (const item of pending) known.set(item.id, item)
        if (!page.data.length && !directoryDone.value) { cognitionError.value = '目录分页未前进，尚未核查完整。'; return }
      }
      const priority = (item: Memory) => (item.metadata?.promotion as { source_episode_id?: string } | undefined)?.source_episode_id === episode.id ? 0 : 1
      pending.sort((a, b) => priority(a) - priority(b))
      const batch = pending.slice(0, 20)
      let index = 0
      await Promise.all(Array.from({ length: 2 }, async () => {
        while (current() && index < batch.length) {
          const item = batch[index++]!
          try {
            const result = traceCache.get(item.id) ?? await memoryService.getMemoryTrace(item.id, context.role_id, abort.signal)
            if (!current()) return
            traceCache.set(item.id, result)
            if (traceCache.size > 200) traceCache.delete(traceCache.keys().next().value!)
            if (result.episodes.some(source => source.id === episode.id) && !cognition.value.some(value => value.id === item.id)) cognition.value.push(result.memory)
            delete unresolved.value[item.id]
            checked.value++
          } catch (failure) {
            if (!current() || isCanceled(failure)) return
            unresolved.value[item.id] = failureText(failure)
          }
          if (current()) setPending(pending.filter(value => value.id !== item.id))
        }
      }))
    } catch (failure) {
      if (current() && !isCanceled(failure)) cognitionError.value = failureText(failure)
    } finally { if (request === detailGeneration) cognitionLoading.value = false }
  }

  async function openTrace(id: string) {
    closeTrace(); traceId.value = id
    const context = roleContextStore.context
    if (!context) return
    const request = traceGeneration
    const abort = traceAbort = new AbortController()
    traceLoading.value = true
    try {
      const result = await memoryService.getMemoryTrace(id, context.role_id, abort.signal)
      if (request === traceGeneration && context.role_id === roleContextStore.context?.role_id) trace.value = result
    } catch (failure) {
      if (request === traceGeneration && !isCanceled(failure)) traceError.value = failureText(failure)
    } finally { if (request === traceGeneration) traceLoading.value = false }
  }
  return {
    episodes, filters, nextCursor, started, totalEstimate, loading, error, selected, tab, hasMore,
    evidence, evidenceTotal, evidenceOffset, evidenceStarted, evidenceLoading, evidenceError,
    cognition, cognitionLoading, cognitionError, checked, directoryRead, directoryTotal, directoryDone,
    cognitionComplete, unresolved, trace, traceLoading, traceError, traceId,
    reset, loadMore, applyFilters, selectEpisode, openEpisodeById, closeDetail, loadEvidence, scanCognition, cancelCognition, openTrace, closeTrace
  }
})
