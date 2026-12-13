/**
 * 笔记本的页面状态（F-V4），工坊和新建向导共用。
 *
 * - 服务端视图 view 与本地草稿 draft 分开：draft 是用户正在写的，保存成功后才和 view 对齐
 * - 版本冲突（409）不覆盖草稿：重新读取时保留本地改过的章，其余章取服务端最新
 * - 应用：先把未保存的草稿保存，再用 operation_id 应用。网络中断等没拿到终态时保留同一个 ID，
 *   下次「应用」重用它（契约 §4：确定终态前不能换 ID）；拿到成功或明确的错误响应才清掉
 * - 应用失败的章级问题按章节分组，供页面在对应章节旁显示和发起「让 AI 补齐」
 */

import { computed, ref, shallowRef } from 'vue'
import {
  NOTEBOOK_CHAPTERS,
  chapterIssuesOf,
  emptyChapters,
  newOperationId,
  notebookService,
  type ApplyResult,
  type ChapterId,
  type ChapterIssue,
  type NotebookChapters,
  type NotebookVersions,
  type NotebookView,
  type ReverseCandidate
} from '@/api/notebook'
import { requestFailure, type RequestFailure } from '@/api/response'

export function useNotebook(roleId: () => string) {
  const view = shallowRef<NotebookView | null>(null)
  const draft = ref<NotebookChapters>(emptyChapters())
  const loading = ref(false)
  const loadError = ref<RequestFailure | null>(null)
  const saving = ref(false)
  const saveError = ref<RequestFailure | null>(null)
  const applying = ref(false)
  const applyWaiting = ref(false)
  const applyError = ref<RequestFailure | null>(null)
  const applyResult = ref<ApplyResult | null>(null)
  const issues = ref<ChapterIssue[]>([])
  const reversing = ref(false)
  const reverseError = ref<RequestFailure | null>(null)
  const reverseCandidate = ref<ReverseCandidate | null>(null)
  /** 没拿到终态的应用操作；下次应用必须重用 */
  let pendingOperation: { id: string; key: string } | null = null
  let applyController: AbortController | null = null

  const definitions = computed(() => view.value?.chapter_definitions ?? [])
  const versions = computed<NotebookVersions | null>(() =>
    view.value ? { notebook_version: view.value.notebook_version, source_revision: view.value.source_revision } : null
  )
  const dirtyChapters = computed(() =>
    NOTEBOOK_CHAPTERS.filter(id => view.value && draft.value[id] !== view.value.chapters[id])
  )
  const dirty = computed(() => dirtyChapters.value.length > 0)
  const issuesByChapter = computed(() => {
    const map = new Map<ChapterId | null, ChapterIssue[]>()
    for (const item of issues.value) map.set(item.chapter_id, [...(map.get(item.chapter_id) ?? []), item])
    return map
  })

  function adopt(next: NotebookView, keepLocal = false) {
    const local = keepLocal ? new Set(dirtyChapters.value) : new Set<ChapterId>()
    const merged = { ...next.chapters }
    for (const id of local) merged[id] = draft.value[id]
    view.value = next
    draft.value = merged
  }

  async function load(options: { keepLocal?: boolean } = {}) {
    loading.value = true
    loadError.value = null
    try {
      adopt(await notebookService.get(roleId()), options.keepLocal)
      if (options.keepLocal) saveError.value = null
    } catch (error) {
      loadError.value = requestFailure(error)
    } finally {
      loading.value = false
    }
  }

  /** 保存草稿；冲突时保留草稿并把错误交给页面（提供「重新读取并保留我的修改」） */
  async function save(): Promise<boolean> {
    if (!versions.value) return false
    if (!dirty.value && view.value?.exists) return true
    saving.value = true
    saveError.value = null
    try {
      adopt(await notebookService.save(roleId(), versions.value, { ...draft.value }))
      return true
    } catch (error) {
      saveError.value = requestFailure(error)
      return false
    } finally {
      saving.value = false
    }
  }

  async function apply(clear: ChapterId[] = []): Promise<ApplyResult | null> {
    applyError.value = null
    applyResult.value = null
    if (!(await save()) || !versions.value) return null
    const request = { ...versions.value, clear_chapter_ids: [...clear].sort() }
    const key = JSON.stringify(request)
    if (!pendingOperation || pendingOperation.key !== key) pendingOperation = { id: newOperationId(), key }
    applying.value = true
    applyWaiting.value = false
    applyController = new AbortController()
    try {
      const result = await notebookService.apply(roleId(), { ...request, operation_id: pendingOperation.id }, {
        signal: applyController.signal,
        onProgress: () => { applyWaiting.value = true }
      })
      pendingOperation = null
      applyResult.value = result
      issues.value = []
      await load()
      return result
    } catch (error) {
      const failure = requestFailure(error)
      // 有 HTTP 状态码才是终态（成功、校验失败、冲突等）；网络断开或取消等没有终态，保留 ID 供重试
      if (failure.status !== null) pendingOperation = null
      applyError.value = failure
      issues.value = chapterIssuesOf(failure.details)
      return null
    } finally {
      applying.value = false
      applyWaiting.value = false
      applyController = null
    }
  }

  /** 页面离开时停止等待；后端的操作仍按自己的终态完成，下次进入 GET 即可看到结果 */
  function stopWaiting() {
    applyController?.abort()
  }

  async function startReverse() {
    if (!versions.value) return
    reversing.value = true
    reverseError.value = null
    try {
      reverseCandidate.value = await notebookService.reverse(roleId(), versions.value)
    } catch (error) {
      reverseError.value = requestFailure(error)
    } finally {
      reversing.value = false
    }
  }

  async function acceptReverse(chapters: NotebookChapters): Promise<boolean> {
    const candidate = reverseCandidate.value
    if (!candidate || !versions.value) return false
    reversing.value = true
    reverseError.value = null
    try {
      adopt(await notebookService.acceptReverse(roleId(), candidate.candidate_token, versions.value, chapters))
      reverseCandidate.value = null
      return true
    } catch (error) {
      reverseError.value = requestFailure(error)
      return false
    } finally {
      reversing.value = false
    }
  }

  function discardReverse() {
    reverseCandidate.value = null
    reverseError.value = null
  }

  function resetChapter(id: ChapterId) {
    if (view.value) draft.value = { ...draft.value, [id]: view.value.chapters[id] }
  }

  return {
    view, draft, definitions, versions, dirty, dirtyChapters,
    loading, loadError, saving, saveError,
    applying, applyWaiting, applyError, applyResult, issues, issuesByChapter,
    reversing, reverseError, reverseCandidate,
    load, save, apply, stopWaiting, startReverse, acceptReverse, discardReverse, resetChapter
  }
}

export type NotebookState = ReturnType<typeof useNotebook>
