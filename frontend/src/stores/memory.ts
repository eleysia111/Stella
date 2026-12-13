/** 记忆管理列表；时间轴状态另归 memoryView。 */
import { defineStore } from 'pinia'
import { computed, ref, watch } from 'vue'
import { memoryService, Memory, MemoryListParams, Retention } from '@/api/memory'
import { failureText, isCanceled } from '@/api/response'
import { useRoleContextStore } from './roleContext'
import { useCatalogActions } from './scopedCatalog'
import { memoryListLayers } from '@/utils/memoryPresentation'

export const useMemoryStore = defineStore('memory', () => {
  const roleContextStore = useRoleContextStore()
  const memories = ref<Memory[]>([])
  const currentPage = ref(1)
  const pageSize = ref(20)
  const totalCount = ref(0)
  const isLoading = ref(false)
  const isSaving = ref(false)
  const error = ref<string | null>(null)
  const searchQuery = ref('')
  const selectedTags = ref<string[]>([])
  const sortBy = ref<MemoryListParams['sortBy']>('updatedAt')
  const sortOrder = ref<'asc' | 'desc'>('desc')
  const retention = ref<Retention | undefined>()
  const includeDormant = ref(false)
  /** G31：事件层（一条条原始消息）默认不列，勾选才显示 */
  const showEventLayer = ref(false)
  const currentMemory = ref<Memory | null>(null)
  const detailLoading = ref(false)
  const detailError = ref<string | null>(null)
  let detailGeneration = 0
  let detailAbort: AbortController | null = null

  const catalog = useCatalogActions<Memory>(
    { items: memories, currentPage, pageSize, totalCount, isLoading, isSaving, error },
    (context, page, size, signal) => memoryService.getMemoryList({
      role_id: context.role_id, page, pageSize: size, search: searchQuery.value, tags: selectedTags.value,
      sortBy: sortBy.value, sortOrder: sortOrder.value,
      retention: retention.value, include_dormant: includeDormant.value,
      layers: memoryListLayers(showEventLayer.value)
    }, signal)
  )

  const allTags = computed(() => [...new Set(memories.value.flatMap(item => item.tags ?? []))].sort())
  const filteredMemories = computed(() => memories.value)
  const paginatedMemories = computed(() => memories.value)

  function closeDetail() {
    detailGeneration++
    detailAbort?.abort()
    detailAbort = null
    currentMemory.value = null
    detailLoading.value = false
    detailError.value = null
  }
  watch(() => roleContextStore.context, closeDetail, { flush: 'sync' })

  async function fetchMemories(params?: MemoryListParams) {
    if (params?.page !== undefined) currentPage.value = params.page
    if (params?.pageSize !== undefined) pageSize.value = params.pageSize
    if (params?.search !== undefined) searchQuery.value = params.search
    await catalog.load()
  }

  async function fetchMemoryDetail(id: string) {
    closeDetail()
    const context = roleContextStore.context
    if (!context) return
    const request = detailGeneration
    const abort = detailAbort = new AbortController()
    detailLoading.value = true
    try {
      const result = await memoryService.getMemoryDetail(id, context.role_id, abort.signal)
      if (request === detailGeneration && context.role_id === roleContextStore.context?.role_id) currentMemory.value = result
    } catch (failure) {
      if (request === detailGeneration && !isCanceled(failure)) detailError.value = failureText(failure)
    } finally {
      if (request === detailGeneration) detailLoading.value = false
    }
  }

  const addMemory = (memory: Omit<Memory, 'id' | 'createdAt' | 'updatedAt'>) =>
    catalog.mutate(context => memoryService.createMemory({ ...memory, role_id: context.role_id } as any))

  const updateMemory = async (id: string, updates: Partial<Memory>) => {
    await catalog.mutate(context => memoryService.updateMemory(id, { ...updates, role_id: context.role_id } as any))
    if (currentMemory.value?.id === id) closeDetail()
  }

  const deleteMemory = async (id: string) => {
    await catalog.mutate(context => memoryService.deleteMemory(id, context.role_id))
    if (currentMemory.value?.id === id) closeDetail()
  }

  async function search(query: string) {
    searchQuery.value = query
    currentPage.value = 1
    await fetchMemories()
  }

  function resetSearch() {
    searchQuery.value = ''
    selectedTags.value = []
    currentPage.value = 1
  }

  return {
    memories, currentPage, pageSize, totalCount, isLoading, isSaving, error,
    currentMemory, detailLoading, detailError, closeDetail,
    searchQuery, selectedTags, sortBy, sortOrder, retention, includeDormant, showEventLayer, allTags,
    filteredMemories, paginatedMemories,
    fetchMemories, fetchMemoryDetail, addMemory, updateMemory, deleteMemory,
    search, resetSearch, clearError: () => { error.value = null }
  }
})
