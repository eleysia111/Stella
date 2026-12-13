import type { Episode, Memory, NarrativeBackfillStatus } from '@/api/memory'
import { formatDuration, formatProjectDateTime, projectDateParts } from '@/utils/time'

/** 存储正文保持原样，只转换不支持的媒体标记。 */
export function readableContent(content: string): string {
  return content.replace(/\[sticker\s+media_unavailable=[^\]]*\]/g, '[表情互动]')
}
export function displayDate(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : formatProjectDateTime(date)
}
/** 月份只由实际返回的情景生成；同月超过 10 张时拆成阅读组，不重复月份标题。 */
export function monthGroups(items: Episode[]) {
  const groups: { key: string; label: string; chunks: Episode[][] }[] = []
  for (const item of items) {
    const date = new Date(item.occurred_at)
    let label = '日期未知'
    if (!Number.isNaN(date.getTime())) {
      const { year, month } = projectDateParts(date)
      label = `${year} 年 ${month} 月`
    }
    let group = groups[groups.length - 1]
    if (!group || group.label !== label) {
      group = { key: item.id, label, chunks: [[]] }
      groups.push(group)
    }
    const chunk = group.chunks[group.chunks.length - 1]!
    if (chunk.length >= 10) group.chunks.push([item])
    else chunk.push(item)
  }
  return groups
}
/**
 * G29（D24 §7.4）：记忆的来源写成「私聊」「群『读书会』」。后端已去重；没有 origins（K34 之前的后端）返回空数组，界面不显示。
 * 群名由后端给（白名单里的群名），取不到时后端给「一个群」，这里原样显示，不加书名号。
 */
export function memoryOriginLabels(origins: readonly { conversation_kind: string; label: string }[] | null | undefined): string[] {
  if (!Array.isArray(origins)) return []
  const labels = origins.map(origin => {
    const label = typeof origin?.label === 'string' ? origin.label.trim() : ''
    if (origin?.conversation_kind === 'private') return '私聊'
    if (origin?.conversation_kind !== 'group') return null
    return !label || label === '一个群' ? '一个群' : `群「${label}」`
  }).filter((label): label is string => Boolean(label))
  return [...new Set(labels)]
}

/** 情景主文案的三种状态：微故事 / 还在整理（先看摘录）/ 回填用完次数仍没有微故事（只有摘录） */
export type EpisodeTextState = 'narrative' | 'organizing' | 'excerpt'

/** 摘录最多几句（Q21） */
export const EXCERPT_SENTENCES = 2

/**
 * Q21（v1.1.10 G34）：摘录只取正文前两句。正文的去重、去占位文案由后端 K43 负责，这里不自己去重；
 * 旧正文是一条条消息用「；」拼起来的，按句末标点和「；」断句，「；」结尾改成句号，截断时加省略号。
 */
export function excerptSentences(value: string, max = EXCERPT_SENTENCES): string {
  const text = value.trim()
  if (!text) return ''
  const pieces = text.match(/[^。！？!?；;\n]+[。！？!?；;…]*|[。！？!?；;…]+/g) ?? [text]
  const sentences = pieces
    .map(piece => piece.trim().replace(/[；;]+$/, '').trim())
    .filter(piece => piece && !/^[。！？!?；;…]+$/.test(piece))
    .map(piece => (/[。！？!?…」』）)]$/.test(piece) ? piece : `${piece}。`))
  if (!sentences.length) return text
  const head = sentences.slice(0, max).join('')
  return sentences.length > max ? `${head.replace(/。$/, '')}……` : head
}

/**
 * G31（A1）→ G34（Q21）：情景的主文案。
 * - 有微故事就只显示微故事；
 * - 没有时显示正文的前两句摘录：`narrative_status = failed`（回填用完尝试次数）标「摘录」，其余标「正在整理」。
 *   K44 之前的后端不给 narrative_status，一律算「正在整理」；
 * - 原始消息（整段正文）只在情景抽屉的「原始消息」折叠段里出现，见 `episodeRawText`。
 * 后端已经把空的、像 JSON 的、和 summary 一样的微故事投影成 null（memory.py `_project_episode_narrative`），这里只防空白。
 */
export function episodeText(episode: { summary?: string | null; narrative?: string | null; narrative_status?: string | null }): {
  text: string
  state: EpisodeTextState
  isExcerpt: boolean
} {
  const narrative = typeof episode.narrative === 'string' ? episode.narrative.trim() : ''
  if (narrative) return { text: narrative, state: 'narrative', isExcerpt: false }
  const state: EpisodeTextState = episode.narrative_status === 'failed' ? 'excerpt' : 'organizing'
  return { text: excerptSentences(readableContent(episode.summary ?? '')), state, isExcerpt: true }
}

/** 情景标签：微故事不加；还在整理、只有摘录各自标出来 */
export function episodeStateLabel(state: EpisodeTextState): string | null {
  if (state === 'organizing') return '正在整理'
  if (state === 'excerpt') return '摘录'
  return null
}

/** 抽屉「原始消息」折叠段里的整段正文 */
export function episodeRawText(episode: { summary?: string | null }): string {
  return readableContent((episode.summary ?? '').trim())
}

/**
 * v1.2 G36：记忆页顶部的回填进度。
 * 「已整理」= generated + failed（failed 是用完尝试次数、只留摘录的，也算整理完了，不会再动），总数 = 三者之和；
 * 剩余时间 = pending ÷ rate_per_hour，速度为 0 或没有时不写时间。没有待整理的返回 null（不显示）。
 */
export function backfillProgressText(status: Pick<NarrativeBackfillStatus, 'pending' | 'generated' | 'failed' | 'rate_per_hour'>): string | null {
  const count = (value: unknown) => (typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0)
  const pending = count(status.pending)
  if (!pending) return null
  const settled = count(status.generated) + count(status.failed)
  const head = `已整理 ${settled} / ${settled + pending} 条，Stella 开着时会继续整理`
  const rate = typeof status.rate_per_hour === 'number' && Number.isFinite(status.rate_per_hour) ? status.rate_per_hour : 0
  if (rate <= 0) return head
  // 不足一分钟也说「1 分钟」，免得出现「大约还要 0 分钟」
  const seconds = Math.max(60, Math.ceil((pending / rate) * 3600 / 60) * 60)
  return `${head}，大约还要 ${formatDuration(seconds)}`
}

/** 回填因供应商拒绝（401 / 403）暂停时的说明；不是这两种原因的暂停不在这里提示 */
export function backfillPauseText(paused: NarrativeBackfillStatus['paused']): { title: string; description: string } | null {
  if (!paused || (paused.reason !== 'llm_http_401' && paused.reason !== 'llm_http_403')) return null
  const cause = paused.reason === 'llm_http_401' ? '供应商说密钥无效（401）' : '供应商说没有权限（403）'
  const retry = paused.retry_at ? new Date(paused.retry_at) : null
  const when = retry && !Number.isNaN(retry.getTime())
    ? `${formatProjectDateTime(retry, { hour: '2-digit', minute: '2-digit', hour12: false })} 会自动再试一次`
    : '过一会儿会自动再试'
  return { title: '整理暂停：模型供应商拒绝了请求', description: `${cause}，这几次不算失败次数，${when}。到供应商页检查密钥和模型权限。` }
}

/** 记忆 metadata 里的微故事；超时、失败（narrative_status 不是 generated）的不算 */
export function memoryNarrative(memory: Pick<Memory, 'metadata'>): string | null {
  const consolidation = memory.metadata?.consolidation as Record<string, unknown> | undefined
  if (!consolidation || typeof consolidation !== 'object') return null
  const status = consolidation.narrative_status
  if (status !== undefined && status !== 'generated') return null
  const narrative = typeof consolidation.narrative === 'string' ? consolidation.narrative.trim() : ''
  return narrative || null
}

const collapseSpace = (value: string) => value.replace(/\s+/g, ' ').trim()

/**
 * G31（A2）：记忆卡片的标题与正文。
 * - 后端没有标题时用正文前 80 字充当标题，于是标题和正文一样（或是正文开头）：这时不显示标题。
 * - 有微故事时微故事是正文，原来的拼接正文退到「原始摘录」。
 */
export function memoryCardText(memory: Pick<Memory, 'title' | 'content' | 'metadata'>): {
  heading: string | null
  body: string
  isNarrative: boolean
  rawExcerpt: string | null
} {
  const content = readableContent(memory.content ?? '')
  const title = collapseSpace(memory.title ?? '').replace(/(\.\.\.|…)$/, '')
  const flatContent = collapseSpace(content)
  const duplicate = !title || flatContent === title || flatContent.startsWith(title)
  const narrative = memoryNarrative(memory)
  return {
    heading: duplicate ? null : collapseSpace(memory.title),
    body: narrative ?? content,
    isNarrative: Boolean(narrative),
    rawExcerpt: narrative && collapseSpace(narrative) !== flatContent ? content : null
  }
}

/** 记忆来源（provenance.extracted_by / record.source）→ 中文。模型名、抽取 schema 这类不认识的值一律算「自动整理」 */
const SOURCE_LABELS: Record<string, string> = {
  user_message: '聊天记录',
  confirmed_message: '聊天记录',
  reply: '她的回复',
  proactive: '她主动说的',
  desktop_user: '手动录入',
  'stella.consolidation': '情景整合',
  'stella.promotion': '记忆晋升',
  'stella.episode_promotion': '记忆晋升',
  fact_extraction: '自动提取',
  model_extraction: '自动提取',
  preference_extraction: '自动提取',
  commitment: '约定',
  seed_fallback: '初始设定'
}

export function sourceTypeLabel(memory: Pick<Memory, 'provenance' | 'metadata'>): string {
  const source = memory.provenance?.extracted_by
  if (!source) return '来源未记录'
  if (SOURCE_LABELS[source]) return SOURCE_LABELS[source]
  if (source.includes('promotion') || memory.metadata?.promotion) return '记忆晋升'
  if (source.includes('consolidation')) return '情景整合'
  return '自动整理'
}

const LIFECYCLE_LABELS: Record<string, string> = {
  candidate: '待确认',
  active: '生效中',
  consolidated: '已整合',
  superseded: '已被更新',
  tombstoned: '已删除'
}

export function lifecycleLabel(value: string | null | undefined): string {
  if (!value) return '未记录'
  return LIFECYCLE_LABELS[value] ?? '状态未知'
}

/** 记忆层 → 中文；不认识的层不露英文 */
const LAYER_LABELS: Record<string, string> = {
  event: '事件层',
  episodic: '情景',
  semantic: '语义',
  belief: '信念',
  core_profile: '核心画像',
  procedural: '习惯',
  session: '会话'
}

export function layerLabel(value: string | null | undefined): string {
  if (!value) return '未分层'
  return LAYER_LABELS[value] ?? '其他'
}

/**
 * G31 / G34：全层管理默认只看整理过的层；事件层（一条条原始消息）要勾选才显示。
 * 作为可重复的 `layers` 查询参数发给后端（K43 / K45，`GET /v1/memory`，total 按筛选后计算）。
 * 勾选时也要显式带上 `event`：K37 标记过的重复 turn 事件只在 layers 含 event 时才返回，不传 layers 拿不到。
 */
export const DEFAULT_MEMORY_LAYERS = ['episodic', 'semantic', 'belief', 'core_profile', 'procedural'] as const
/** 后端 `MemoryLayerName` 的全部取值 */
export const ALL_MEMORY_LAYERS = ['event', 'episodic', 'semantic', 'procedural', 'core_profile', 'session', 'belief'] as const

export function memoryListLayers(showEventLayer: boolean): string[] {
  return showEventLayer ? [...ALL_MEMORY_LAYERS] : [...DEFAULT_MEMORY_LAYERS]
}

/** 「技术信息」折叠区的行：机器 ID 和原始枚举只在这里出现 */
export function memoryTechnicalRows(memory: Pick<Memory, 'id' | 'provenance' | 'lifecycle' | 'layer' | 'metadata'>): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [{ label: '记忆 ID', value: memory.id }]
  const provenance = memory.provenance
  if (provenance?.source_event_id) rows.push({ label: '来源事件 ID', value: provenance.source_event_id })
  if (provenance?.extracted_by) rows.push({ label: '提取方式', value: provenance.extracted_by })
  if (provenance?.evidence_ids?.length) rows.push({ label: '证据事件', value: provenance.evidence_ids.join('\n') })
  if (memory.layer) rows.push({ label: '层', value: memory.layer })
  if (memory.lifecycle) rows.push({ label: '生命周期', value: memory.lifecycle })
  const model = memory.metadata?.consolidation?.model
  if (typeof model === 'string' && model) rows.push({ label: '微故事模型', value: model })
  return rows
}
