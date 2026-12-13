/**
 * 角色世界日程只读 API
 *
 * 契约：docs/API-COVERAGE.md「2026-11-05：世界日程与联系人印象」
 *   GET /v1/roles/{role_id}/world-state[?day_key=YYYY-MM-DD]（D24 §7.3：不带 scope 的路径）
 *
 * 后端直接投影 Core 的 WorldState，不做文案加工。前端只负责把枚举翻译成中文，
 * 不得改写 material（活动事实陈述）或拼接角色台词。
 *
 * 「正在进行」只认响应里的 slot / current_entry：角色世界有自己的时区与 07:00 日界，
 * 用浏览器本地时间推算必然在跨日、跨时区时出错。
 */
import { apiClient } from './client'
import { Envelope, unwrap } from './response'

export interface SlotDefinition {
  id: string
  start: string
  end: string
  note?: string
}

export interface WorldEntry {
  entry_id: string
  activity_id: string
  place: string
  /** 后端解析的地点中文名；地点表里查不到时为 null */
  place_name: string | null
  slot: string
  /** 事实陈述（不是台词），原样显示 */
  material: string
  share_value: number
  mood_delta: number
  source: string
  /** D9（K10）：这条实际覆盖的时段数（跨时段活动 > 1；被「从现在开始重新生成」截断后变小）。旧后端缺省 */
  span_slots?: number
}

/** D9：当前时段的条目；由更早的跨时段活动覆盖时 continues_from 是那条活动开始的时段，否则 null */
export interface WorldCurrentEntry extends WorldEntry {
  continues_from?: string | null
}

/** D9：被跨时段活动覆盖、自己没有条目的时段 */
export interface WorldContinuation {
  slot: string
  entry_id: string
  continues_from: string
}

export interface WorldEncounter {
  mate_id: string
  name: string
  place: string
  relation: string
}

/**
 * 承诺叠加的主体。
 * - string：已按该联系人/主用户叠加承诺
 * - null：未配置主用户，返回的是基础日程
 * - ambiguous：配置了多个主用户，无法确定叠加谁的承诺，同样返回基础日程
 */
export type CommitmentSubject = string | null | { status: 'ambiguous'; configured_count: number }

export interface WorldState {
  role_id: string
  /** D24：一律为 wechatauto，前端忽略 */
  scope_id?: string
  /** 后端真实时间（世界时区），不是请求参数 */
  now: string
  day_key: string
  season: string
  weather: string
  day_kind: string
  /** 当前时段 id；可能是没有任何活动的时段 */
  slot: string
  timezone_name: string
  /** [festival_id, phase] */
  festivals: [string, string][]
  physics_facts: string[]
  slot_definition: SlotDefinition[]
  current_entry: WorldCurrentEntry | null
  /** 已按 slot_definition 顺序排列，含尚未到来的时段 */
  entries: WorldEntry[]
  /** D9（K10）：被跨时段活动覆盖、自己没有条目的时段（含未来时段，前端只显示到当前时段）。旧后端缺省 */
  continuations?: WorldContinuation[]
  encounters: WorldEncounter[]
  updated_at: string
  commitments_applied: boolean
  commitment_subject: CommitmentSubject
  /**
   * 当天被日子类型占用的时段（world.yaml day_kinds.restricted_slots，如上学日白天在校）。
   * 与 plan_day() 抽样用的是同一份；无限制时为 []。
   */
  restricted_slots: string[]
  /** 内容作者在 world.yaml 写的说明，如「在学校」；未配置时为 null */
  restricted_label: string | null
  // ---- N9 §9（v1.1 G3）：模型日程。后端交付前这些字段缺省，界面按「未提供」处理，不猜 ----
  /** seed = 种子抽取；seed_fallback = 模型失败后降级为种子抽取；model = 模型生成 */
  plan_source?: PlanSource
  plan_revision?: number
  /** 只在 seed_fallback 时给出，枚举见 N9 §8 */
  fallback_reason_code?: string | null
  /** 当天还能「从现在开始重新生成」几次（每天 3 次）；非当前逻辑日恒为 0 */
  regenerate_remaining?: number
  /**
   * N8 第三稿 D1 / v1.1.1 D6：**已保存的**微信渠道设置里有主用户为 true，与渠道是否运行无关；
   * 跳过或未配置为 false（约定不会进入日程）
   */
  primary_user_configured?: boolean
  /** D6：微信渠道处于 connected / degraded 时为 true。只用来提示「没有新消息进来」，不影响日程；旧后端缺省 */
  channel_running?: boolean
  /**
   * D18（K23）：伴侣主页「主动消息」一行。读不出时为 null（不影响其余字段）；旧后端缺省（不显示）。
   * 对象是第一个主动消息目标，没有时为已保存的「这就是我」
   */
  proactive_status?: ProactiveStatus | null
}

/** D18：主动消息状态，只读落盘数据，重启前后一致 */
export interface ProactiveStatus {
  /** desktop-full 渠道在运行并且打开了主动消息 */
  enabled: boolean
  /** 关系等级（RelationshipTier）；没有主动目标时为 null */
  tier: string | null
  /** minimum = 是「这就是我」的最低关系撑着；earned = 聊出来的 */
  tier_source: 'minimum' | 'earned' | null
  sent_today: number
  quota_today: number
  /** 最近一条 proactive_decision 审计（D19），时间为 Asia/Shanghai */
  last_decision: ProactiveDecision | null
}

export interface ProactiveDecision {
  at: string | null
  /** K31：failed = 发送失败，不计入 sent_today */
  action: 'suppress' | 'defer' | 'sent' | 'failed'
  /** 调度器原因码；发送时为候选类型码 */
  reason: string
  next_at: string | null
}

export type PlanSource = 'seed' | 'seed_fallback' | 'model'

/** POST /schedule/regenerate 的结果（N9 §7，形状对齐 codex/v11-k3-schedule 的 _plan_view） */
export interface ScheduleRegenerateResult {
  role_id: string
  day_key: string
  plan_source: PlanSource
  plan_revision: number
  preserved_entry_ids: string[]
  regenerate_remaining: number
  replayed: boolean
  entries: (WorldEntry & { at_minute?: number | null; participants?: string[] })[]
}

export async function getWorldState(
  roleId: string,
  options: { dayKey?: string; signal?: AbortSignal } = {}
): Promise<WorldState> {
  if (!roleId) throw new Error('role_id is required for world state')
  return unwrap(
    await apiClient.get<Envelope<WorldState>>(
      `/v1/roles/${encodeURIComponent(roleId)}/world-state`,
      {
        // day_key 是断言而不是查询：与后端当前逻辑日不一致时返回 409
        params: options.dayKey ? { day_key: options.dayKey } : undefined,
        signal: options.signal
      }
    )
  )
}

/**
 * 「从现在开始重新生成」（N9 §7 + V1.1-PLAN §4.2 D2）：服务端自己取 now，从当前时段的开头重写，
 * 已经结束的时段保留。只能针对当前逻辑日；模型或校验失败时原计划不变，返回具体错误。
 * operation_id 由调用方生成，网络失败时用同一个重发，不会产生第二次模型调用。
 */
export async function regenerateSchedule(
  roleId: string,
  request: { operation_id: string; day_key: string; expected_plan_revision: number }
): Promise<ScheduleRegenerateResult> {
  if (!roleId) throw new Error('role_id is required for schedule regeneration')
  return unwrap(
    await apiClient.post<Envelope<ScheduleRegenerateResult>>(
      `/v1/roles/${encodeURIComponent(roleId)}/schedule/regenerate`,
      request,
      // 一次模型调用，比普通请求慢
      { timeout: 120000 }
    )
  )
}

/** 降级原因（N9 §8 reason_code）的中文说明；未登记的原样显示 */
const FALLBACK_REASON_LABELS: Record<string, string> = {
  NO_ACTIVE_PROVIDER: '没有可用的模型供应商',
  PROVIDER_TIMEOUT: '供应商请求超时',
  PROVIDER_UNREACHABLE: '连不上供应商',
  PROVIDER_REJECTED: '供应商拒绝了请求',
  MODEL_OUTPUT_INVALID: '模型给出的日程格式不对',
  WORLD_VALIDATION_FAILED: '模型给出的日程没通过世界设定校验',
  ACTIVITY_TEXT_SLOT_MISMATCH: '模型写的活动和占用的时段对不上',
  COMMITMENT_CONFLICT: '模型给出的日程和约定冲突',
  WORLD_REVISION_CONFLICT: '生成期间世界设定或约定改过了',
  SCHEDULE_WRITE_FAILED: '日程写入失败'
}

/**
 * 重新生成失败时 details.slot / details.field 的中文定位（D9 / G10）。
 * field 以 `.slot` 结尾说明是时段本身不对（已被占用或已经开始）；其余只说是哪个时段的那一条。
 * 没有 slot 时返回空串，不猜。
 */
export function scheduleFailureSlotText(details: Record<string, unknown> | undefined): string {
  const slot = typeof details?.slot === 'string' && details.slot ? details.slot : null
  if (!slot) return ''
  const field = typeof details?.field === 'string' ? details.field : ''
  if (field.endsWith('.slot')) return `模型把内容排进了已被占用或已经开始的${slotLabel(slot)}`
  return `问题出在${slotLabel(slot)}的那一条`
}

export function fallbackReasonLabel(code: string | null | undefined): string {
  if (!code) return '原因未知'
  return FALLBACK_REASON_LABELS[code] ?? code
}

// ---------------------------------------------------------------------------
// 展示映射：只翻译枚举，未知值原样显示，不猜测
// ---------------------------------------------------------------------------

const SLOT_LABELS: Record<string, string> = {
  late: '深夜',
  early: '清晨',
  forenoon: '上午',
  noon: '中午',
  afternoon: '午后',
  evening: '傍晚',
  night: '夜里'
}

const SEASON_LABELS: Record<string, string> = {
  spring: '春',
  rainy: '梅雨',
  summer: '盛夏',
  typhoon: '台风季',
  // v1.1 K3 把秋天拆成初秋、深秋（N9 §11）
  early_autumn: '初秋',
  autumn: '深秋',
  winter: '冬'
}

const WEATHER_LABELS: Record<string, string> = {
  clear: '晴',
  cloudy: '多云',
  rain: '雨',
  humid: '潮湿',
  wind: '大风',
  storm: '暴风雨'
}

const DAY_KIND_LABELS: Record<string, string> = {
  weekday: '上学日',
  weekend: '周末',
  holiday: '假期',
  exam: '考试期'
}

export const slotLabel = (id: string) => SLOT_LABELS[id] ?? id
export const seasonLabel = (id: string) => SEASON_LABELS[id] ?? id
export const weatherLabel = (id: string) => WEATHER_LABELS[id] ?? id
export const dayKindLabel = (id: string) => DAY_KIND_LABELS[id] ?? id

/** D9：这个时段没有自己的条目，是更早开始的活动还在继续 */
export interface ScheduleContinuation {
  entry: WorldEntry
  /** 活动开始的时段 id */
  from: string
}

export interface ScheduleRow {
  slot: SlotDefinition
  label: string
  entries: WorldEntry[]
  continuation: ScheduleContinuation | null
  /** 当前时段（来自后端 slot，不是本地时间推算） */
  current: boolean
  /** 当前时段之前 */
  past: boolean
  /** 该时段被日子类型占用（如上学日白天在校），自由活动池不会安排活动 */
  restricted: boolean
}

/**
 * 「今天」到目前为止的日程：深夜起到当前时段为止。
 *
 * 不展示未来时段。DayPlan 在 07:00 就把一整天抽好了，material 写的是已完成的
 * 事实（「炒了饭」），把傍晚、夜里的内容提前摆出来等于剧透她还没过的时间。
 * 这和 Core 的口径一致：RoleLifeEventSource.matured_events 也只放出已开始的时段。
 *
 * 顺序以接口 slot_definition 为准。slot_definition 之外的时段（节日注入等）
 * 只有它就是当前时段时才显示，因为无法判断它在时间线上的位置。
 */
export function scheduleRows(state: WorldState): ScheduleRow[] {
  const currentIndex = state.slot_definition.findIndex(slot => slot.id === state.slot)
  const restricted = new Set(state.restricted_slots ?? [])
  // D9：只认后端给的 continuations，不按 duration 自己推算；指向不存在的条目时丢掉，不猜
  const continuationOf = (slot: string): ScheduleContinuation | null => {
    const row = state.continuations?.find(item => item.slot === slot)
    const covering = row ? state.entries.find(entry => entry.entry_id === row.entry_id) : undefined
    return row && covering ? { entry: covering, from: row.continues_from } : null
  }
  // 当前时段不在 slot_definition 里时无法定位时间线，只展示当前那一行
  const visible = currentIndex >= 0 ? state.slot_definition.slice(0, currentIndex + 1) : []
  const rows: ScheduleRow[] = visible.map((slot, index) => ({
    slot,
    label: slotLabel(slot.id),
    entries: state.entries.filter(entry => entry.slot === slot.id),
    continuation: continuationOf(slot.id),
    current: index === currentIndex,
    past: index < currentIndex,
    restricted: restricted.has(slot.id)
  }))
  const known = new Set(state.slot_definition.map(slot => slot.id))
  if (!known.has(state.slot)) {
    rows.push({
      slot: { id: state.slot, start: '', end: '' },
      label: slotLabel(state.slot),
      entries: state.entries.filter(entry => entry.slot === state.slot),
      continuation: continuationOf(state.slot),
      current: true,
      past: false,
      restricted: restricted.has(state.slot)
    })
  }
  return rows
}

export interface ScheduleGroup {
  key: string
  /** 单个时段为「清晨」，合并后为「深夜 – 中午」 */
  label: string
  entries: WorldEntry[]
  continuation: ScheduleContinuation | null
  current: boolean
  past: boolean
  restricted: boolean
}

/**
 * 把连续的空时段合并成一行，避免一列重复的「没什么特别的事」。
 * 只合并「过去、无活动、没有跨时段活动覆盖、restricted 相同」的相邻行；有活动的行和当前时段永远单独成行，
 * 保证「此刻」标记和每条真实发生过的事都清楚可见。
 */
export function compactSchedule(rows: ScheduleRow[]): ScheduleGroup[] {
  const groups: ScheduleGroup[] = []
  let run: ScheduleRow[] = []
  const flush = () => {
    if (!run.length) return
    const first = run[0]
    const last = run[run.length - 1]
    groups.push({
      key: run.map(row => row.slot.id).join('+'),
      label: run.length === 1 ? first.label : `${first.label} – ${last.label}`,
      entries: [],
      continuation: null,
      current: false,
      past: true,
      restricted: first.restricted
    })
    run = []
  }
  for (const row of rows) {
    const mergeable = row.past && !row.current && row.entries.length === 0 && !row.continuation
    if (mergeable && (!run.length || run[0].restricted === row.restricted)) {
      run.push(row)
      continue
    }
    flush()
    if (mergeable) {
      run.push(row)
      continue
    }
    groups.push({
      key: row.slot.id,
      label: row.label,
      entries: row.entries,
      continuation: row.continuation,
      current: row.current,
      past: row.past,
      restricted: row.restricted
    })
  }
  flush()
  return groups
}

/**
 * 今天还剩几个时段没到。只给数量，不透露内容。
 */
export function remainingSlotCount(state: WorldState): number {
  const currentIndex = state.slot_definition.findIndex(slot => slot.id === state.slot)
  return currentIndex >= 0 ? state.slot_definition.length - currentIndex - 1 : 0
}
