/**
 * 生成链候选字段的中文名。字段本身来自 B5 契约 §5 / 后端 generation_schema；这里只管显示，
 * 没登记的字段原样显示键名，不猜含义。
 */
import type { GenerationContent, GenerationStepName } from '@/api/roleGeneration'

export const FIELD_LABELS: Record<string, string> = {
  // 1 外貌
  summary: '整体', age_range: '年龄段', build: '体态', hair: '头发', eyes: '眼睛', clothing: '服饰', features: '显著特征',
  // 2 性格
  stated: '你写明的', inferred: '模型推测的', cares: '在意的事', boundaries: '边界', tendencies: '行为倾向', temper: '脾气',
  // 3 来历
  background: '背景', past: '过去', motivation: '动机', undetermined: '还没定的',
  // 4 说话方式
  sentence_length: '长短与节奏', tone: '语气', punctuation: '标点', catchphrases: '口癖', address: '称呼',
  forbidden_expressions: '不用的说法', blacklist_extra: '发送前额外禁用词', limits: '各档字数与条数上限',
  // 5 语气范例
  band_reminders: '各档运行期提醒', tone_examples: '语气范例', avoid_prefer: '不要这样说 → 要这样说',
  stranger: '陌生', acquaintance: '熟人', close: '亲近', romantic_interest: '动心', confirmed_romance: '恋人',
  tense: '别扭时', reminder: '提醒', avoid: '不要这样说', prefer: '要这样说',
  // 6 生活的地方
  places: '地点', geography: '地理', description: '描述', seasons: '季节', weather: '天气', weather_events: '天气事件',
  physics: '物理约束', constraints: '约束', kind: '类型', kinds: '天气种类', tags: '标签', provenance: '来源', months: '月份',
  name: '名称', fact: '事实', enabled: '启用', restricted_slots: '受限时段', anchor: '起算日',
  // 7 作息与活动库
  day_boundary_minute: '日界（分钟）', slots: '时段', weekly_rhythm: '每周节奏', day_kinds: '日子类型', holidays: '假期',
  activities: '活动', material: '活动', place: '地点', weather_block: '不在这些天气做', duration_slots: '占用时段数',
  share_value: '分享价值', tier_floor: '关系门槛', mood_delta: '心境变化', weight: '权重', unfinished: '未完待续',
  // 8 节日与特殊时期
  festivals: '节日', special_periods: '特殊时期', calendar: '日期', note: '备注', day_kind: '日子类型',
  inject: '当天的活动', window: '前后天数', pre: '提前', during: '持续', post: '之后', optional: '可有可无', offset: '相对起算日',
  start: '开始', end: '结束', month: '月', day: '日', day_from: '从', day_to: '到', nth: '第几个', weekday: '星期', type: '类型',
  dates: '日期列表',
  // 天气、物理与活动的细项（兜底编辑器和候选表格里会出现）
  seasonal_weights: '各季节天气比例', blocks: '这种天气不做的事', forbid: '不会出现的词', warmth: '冷暖', season: '季节',
  min_gap_days: '至少隔几天', followups: '之后可能接着做', add_weight: '增加的权重', within_days: '几天内', when: '什么时候',
  weekdays: '星期几', exclude_day_kinds: '这些日子不做', month_day: '每年这一天', date: '日期', at_minute: '几点（分钟）',
  material_by_season: '按季节换的说法', exclusive_group: '互斥分组', unfinished_hint: '未完待续的说明', day_boundary: '日界',
  restricted_label: '受限时的说明', weight_multiplier: '权重倍数', mood_bonus: '心境加成',
  // 9 身边的人
  people: '身边的人', relation: '关系', encounterable: '能遇到', anchors: '常在的地方', residence: '住在', traits: '特点',
  do_not_say: '不要提的', missing: '还缺', questions: '待确认'
}

const VALUE_LABELS: Record<string, string> = {
  declared: '你写的', inferred: '推测', stranger: '陌生', acquaintance: '熟人', close: '亲近',
  home: '家', school: '学校', public: '公共场所', nature: '户外', other: '其他',
  // B4 标准 7 时段
  early: '清晨', forenoon: '上午', noon: '中午', afternoon: '下午', evening: '傍晚', night: '晚上', late: '深夜',
  // 天气种类与日子类型（后端 generation_schema 的枚举）
  clear: '晴', cloudy: '阴', rain: '雨', humid: '闷热', wind: '大风', storm: '暴风雨', snow: '雪', fog: '雾',
  // 节日日期的四种写法（后端 festival_calendar）
  fixed_gregorian: '每年固定一天', date_range: '每年某月的几天', nth_weekday: '某月第几个星期几', explicit_dates: '指定的具体日期',
  weekday: '工作日', weekend: '周末', holiday: '假期', exam: '考试', event_day: '活动日', event_prep: '活动准备', afterglow: '活动之后'
}

/** 枚举值的中文名（地点类型、来源、时段、天气、日子类型、关系档位）；没登记的原样返回 */
export function valueLabel(value: string): string {
  return VALUE_LABELS[value] ?? value
}

export function fieldLabel(key: string): string {
  return FIELD_LABELS[key] ?? key
}

/** 表格单元格与行内展示：数组用顿号连起来，对象写成「字段：值」，枚举值换成中文；不给用户看 JSON */
export function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'string') return VALUE_LABELS[value] ?? value
  if (typeof value === 'number') return String(value)
  if (Array.isArray(value)) return value.length ? value.map(displayValue).join('、') : '—'
  if (typeof value === 'object') {
    const date = calendarText(value as Record<string, unknown>)
    if (date) return date
    const parts = Object.entries(value as Record<string, unknown>)
      .filter(([key, item]) => key !== 'id' && item !== '' && !(Array.isArray(item) && !item.length))
      .map(([key, item]) => `${fieldLabel(key)}：${displayValue(item)}`)
    return parts.length ? parts.join('；') : '—'
  }
  return String(value)
}

function monthDay(value: unknown): [number, number] | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const record = value as Record<string, unknown>
  const keys = Object.keys(record)
  if (keys.length !== 2 || typeof record.month !== 'number' || typeof record.day !== 'number') return null
  return [record.month, record.day]
}

/**
 * 日期写成中文：`{month, day}` →「12 月 20 日」；特殊时期 `{start, end}` →「7 月 20 日 – 8 月 31 日」，
 * 开始晚于结束是跨年（D12）→「12 月 20 日 – 次年 2 月 15 日」。其他形状返回 null，走通用展示。
 */
function calendarText(record: Record<string, unknown>): string | null {
  const single = monthDay(record)
  if (single) return `${single[0]} 月 ${single[1]} 日`
  if (Object.keys(record).length !== 2) return null
  const start = monthDay(record.start)
  const end = monthDay(record.end)
  if (!start || !end) return null
  const crossYear = start[0] * 100 + start[1] > end[0] * 100 + end[1]
  return `${start[0]} 月 ${start[1]} 日 – ${crossYear ? '次年 ' : ''}${end[0]} 月 ${end[1]} 日`
}

/** 每步一句话说明：给用户看这一步要做什么 */
export const STEP_HINTS: Record<GenerationStepName, string> = {
  appearance: '从你给的一句话、关键词或图片，写出她的样子。',
  personality: '由外貌和起点推出性格、在意的事和脾气。模型推测的会单独列出。',
  history: '由性格推出背景和过去，不写需要真实世界知识才能核实的细节。',
  speaking_style: '由性格和来历推出说话长短、口癖、标点和称呼。',
  tone: '按陌生、熟人、亲近、动心、恋人五档写提醒和对话范例，加上别扭时的提醒，以及「不要这样说 → 要这样说」。旧会话仍是前三档。',
  places: '由来历推出她住在哪、常去哪，以及气候和天气的实际约束。',
  rhythm: '由性格和地点生成作息和活动库，每条活动带季节、天气、时段、关系门槛等字段。',
  festivals: '按她生活的地方生成节日和特殊时期。可以跳过。',
  people: '身边的人只能由你来写，模型不会编造。可以跳过。'
}

/** 依赖摘要：「依据已采纳的：性格、来历」 */
export function contentPreview(content: GenerationContent | null | undefined): string {
  if (!content) return ''
  const first = Object.values(content).find(value => typeof value === 'string' && value.trim())
  return typeof first === 'string' ? first.slice(0, 40) : ''
}
