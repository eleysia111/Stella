/**
 * 供应商中心（规划 §5.9）的纯函数：预设、测试结果文案、最近一次测试的状态灯、旧 localStorage 迁移。
 * 不依赖 Vue，契约测试直接转成 CommonJS 跑。
 */

import { ERROR_CODE_COPY } from '@/api/errors'
import type { RequestFailure } from '@/api/response'
import type {
  ImageProviderTest,
  ProviderConfig,
  ProviderInput,
  ProviderKind,
  ProviderLastTest,
  ProviderTestMode,
  ProviderTestResult,
  ProviderType
} from '@/api/settings'
import { formatProjectDateTime } from './time'

export interface ProviderPreset {
  key: string
  label: string
  name: string
  type: ProviderType
  endpoint: string
}

/**
 * 只预填名称、类型和地址。地址 2026-11-08 逐个对照官方文档核实，出处见
 * docs/design/acceptance/f7-providers/README.md。没有文档化 GET /models 的厂商（阿里云百炼、智谱）
 * 不放进预设：「测试连接」和「获取模型」都依赖它，用户可以走「自定义」自己填。
 */
export const PROVIDER_PRESETS: ProviderPreset[] = [
  { key: 'openai', label: 'OpenAI', name: 'OpenAI', type: 'openai', endpoint: 'https://api.openai.com/v1' },
  { key: 'deepseek', label: 'DeepSeek', name: 'DeepSeek', type: 'openai', endpoint: 'https://api.deepseek.com' },
  { key: 'moonshot', label: 'Moonshot（Kimi）', name: 'Moonshot', type: 'openai', endpoint: 'https://api.moonshot.cn/v1' },
  { key: 'siliconflow', label: '硅基流动 SiliconFlow', name: '硅基流动', type: 'openai', endpoint: 'https://api.siliconflow.cn/v1' },
  { key: 'openrouter', label: 'OpenRouter', name: 'OpenRouter', type: 'openai', endpoint: 'https://openrouter.ai/api/v1' },
  { key: 'ollama', label: '本地服务 · Ollama', name: '本地 Ollama', type: 'openai', endpoint: 'http://127.0.0.1:11434/v1' },
  { key: 'lmstudio', label: '本地服务 · LM Studio', name: '本地 LM Studio', type: 'openai', endpoint: 'http://127.0.0.1:1234/v1' },
  { key: 'custom', label: '自定义', name: '', type: 'openai', endpoint: '' }
]

export const PROVIDER_TYPE_OPTIONS: { label: string; value: ProviderType }[] = [
  { label: 'OpenAI 兼容', value: 'openai' },
  { label: '自定义', value: 'custom' }
]

export function formatLatency(ms: number | null | undefined): string {
  if (typeof ms !== 'number') return ''
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`
}

export type LightStatus = 'ok' | 'error' | 'unknown'

export interface TestSummary {
  status: LightStatus
  label: string
  detail: string
}

function formatTestedAt(value: string): string {
  const tested = new Date(value)
  if (Number.isNaN(tested.getTime())) return ''
  return formatProjectDateTime(tested, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
}

/**
 * 列表和控制台的状态灯显示哪一项（D10 / G11）：优先生成测试；没测过生成时显示连接测试。
 * 只看后端给的 last_tests，不自己推断。
 */
export function providerStatusTest(provider: Pick<ProviderConfig, 'last_tests'> | null | undefined): ProviderLastTest | ImageProviderTest | null {
  const tests = provider?.last_tests
  return tests?.image ?? tests?.generation ?? tests?.models ?? null
}

/** 一条测试记录的摘要（状态灯用）；不自己推断 */
export function lastTestSummary(last: ProviderLastTest | ImageProviderTest | null | undefined): TestSummary {
  if (!last) return { status: 'unknown', label: '还没有测试过', detail: '' }
  if (last.mode === 'image') {
    // K19a：ok 要三项都通过，所以按三项各自判断。不能带参考图 = 画不了表情包，标红写原因；只差透明底不算失败（本地去底）
    if (last.generations_ok && !last.edits_ok) return { status: 'error', label: '能生图，但不能带参考图', detail: formatTestedAt(last.tested_at) }
    if (last.generations_ok && last.edits_ok) {
      const latency = formatLatency(last.latency_ms)
      return { status: 'ok', label: `生图正常${last.transparent ? '' : ' · 会去掉白底'}${latency ? ` · ${latency}` : ''}`, detail: formatTestedAt(last.tested_at) }
    }
  }
  const kind = last.mode === 'image' ? '生图' : last.mode === 'generation' ? '生成' : '连接'
  const when = formatTestedAt(last.tested_at)
  if (last.ok) {
    const latency = formatLatency(last.latency_ms)
    return { status: 'ok', label: `${kind}正常${latency ? ` · ${latency}` : ''}`, detail: when }
  }
  // 未登记的 code 原样显示，不猜原因
  const reason = (last.error_code ? ERROR_CODE_COPY[last.error_code]?.message ?? last.error_code : '').replace(/。$/, '')
  return { status: 'error', label: `${kind}测试失败`, detail: [reason, when].filter(Boolean).join(' · ') }
}

/** 测试成功的一行结果：「可连接 · 142 ms · 37 个模型」/「生成正常 · 1.8 s」 */
export function testResultText(result: ProviderTestResult, mode: ProviderTestMode): string {
  const latency = formatLatency(result.latency_ms)
  if (mode === 'generation') {
    return ['生成正常', latency, result.model].filter(Boolean).join(' · ')
  }
  const count = typeof result.modelCount === 'number' ? `${result.modelCount} 个模型` : ''
  return ['可连接', latency, count].filter(Boolean).join(' · ')
}

/** 上游错误补一句上游状态码（规划 §5.9「厂商服务出错（附上游状态码）」）；其余错误原样 */
export function upstreamNote(failure: RequestFailure): string {
  const status = failure.details?.upstream_status
  if (!failure.code.startsWith('UPSTREAM_') || typeof status !== 'number') return ''
  return `厂商返回 HTTP ${status}`
}

// ---------------------------------------------------------------- 生图供应商（N12 §2）

export const PROVIDER_KIND_OPTIONS: { label: string; value: ProviderKind; description: string }[] = [
  { label: '对话', value: 'chat', description: '伴侣聊天、生成角色、看图打标签。' },
  { label: '生图', value: 'image', description: '画表情包。只支持 OpenAI 兼容的 images/generations 和 images/edits（带参考图）。' }
]

export const PROVIDER_KIND_LABELS: Record<ProviderKind, string> = { chat: '对话', image: '生图' }

/** N12 §1、§4：不能带参考图就画不出同一个角色，手动画和伴侣现画都不可用 */
export const IMAGE_EDITS_UNSUPPORTED_TEXT = '画不出同一个角色，「画一张」和「伴侣现画」都不可用。可以保存、设为使用中，但要画表情包得换一个能带参考图（images/edits）的生图供应商。'

export interface ImageTestRow {
  key: 'generations' | 'edits' | 'transparent'
  label: string
  status: LightStatus
  text: string
}

/** 「测试生成一张」三项结果；整体失败（上游错误）时三项都标未通过，原因由调用方另行显示 */
export function imageTestRows(test: ImageProviderTest | null | undefined): ImageTestRow[] {
  const rows: Omit<ImageTestRow, 'status' | 'text'>[] = [
    { key: 'generations', label: 'images/generations' },
    { key: 'edits', label: 'images/edits（带参考图）' },
    { key: 'transparent', label: '透明底 PNG' }
  ]
  if (!test) return rows.map(row => ({ ...row, status: 'unknown', text: '还没有测试' }))
  const passed: Record<ImageTestRow['key'], boolean> = { generations: test.generations_ok, edits: test.edits_ok, transparent: test.transparent }
  return rows.map(row => {
    const ok = passed[row.key]
    if (row.key === 'transparent') {
      // 不带透明通道不是硬失败：画出来以后本地去底（K19 实现要点）
      return { ...row, status: ok ? 'ok' : 'unknown', text: ok ? '支持' : test.generations_ok ? '不支持，会去掉白底' : '没测到' }
    }
    return { ...row, status: ok ? 'ok' : 'error', text: ok ? '通过' : '未通过' }
  })
}

/** 设为使用中的条件（N12 §2）：generations_ok；没测过或没通过时给出原因 */
export function imageActivateBlocker(test: ImageProviderTest | null | undefined): string {
  if (!test) return '先点「测试生成一张」，images/generations 通过后才能设为使用中'
  if (!test.generations_ok) return 'images/generations 没有通过测试，不能设为使用中'
  return ''
}

/** 生成新供应商的 id：后端要求单段路径、不含空白 */
export function newProviderId(name: string, now: number = Date.now()): string {
  const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 24)
  return `provider-${slug || 'custom'}-${now.toString(36)}`
}

// ---------------------------------------------------------------- 旧 localStorage 迁移

export const LEGACY_PROVIDERS_KEY = 'stella_providers'

/**
 * 旧版设置页把供应商存在 localStorage 的 stella_providers 里（含明文 apiKey）。
 * 这里只挑出能提交给后端的条目：去掉 apiKey、补默认值；已经在后端存在（同 id 或同名同地址）的不再提交。
 * 格式不对的条目跳过并计数，不猜字段。
 */
export interface LegacyMigrationPlan {
  candidates: ProviderInput[]
  skipped: number
  duplicates: number
}

export function planLegacyMigration(raw: string | null, existing: ProviderConfig[]): LegacyMigrationPlan | null {
  if (raw === null) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return { candidates: [], skipped: 1, duplicates: 0 }
  }
  if (!Array.isArray(parsed)) return { candidates: [], skipped: 1, duplicates: 0 }

  const plan: LegacyMigrationPlan = { candidates: [], skipped: 0, duplicates: 0 }
  const seen = new Set(existing.map(item => item.id))
  const sameTarget = (name: string, endpoint: string) =>
    existing.some(item => item.name === name && item.endpoint === endpoint)

  for (const entry of parsed) {
    const item = entry as Record<string, unknown> | null
    const name = typeof item?.name === 'string' ? item.name.trim() : ''
    const endpoint = typeof item?.endpoint === 'string' ? item.endpoint.trim() : ''
    if (!item || !name || !/^https?:\/\//.test(endpoint)) {
      plan.skipped += 1
      continue
    }
    const legacyId = typeof item.id === 'string' && /^[^/\\\s]+$/.test(item.id) ? item.id : null
    if ((legacyId && seen.has(legacyId)) || sameTarget(name, endpoint)) {
      plan.duplicates += 1
      continue
    }
    const id = legacyId ?? newProviderId(name, Date.now() + plan.candidates.length)
    seen.add(id)
    plan.candidates.push({
      id,
      name,
      type: item.type === 'custom' ? 'custom' : 'openai',
      endpoint,
      // 明文密钥不随迁移提交，迁移后由用户在表单里重新填写
      selected_model: typeof item.selected_model === 'string' && item.selected_model.trim() ? item.selected_model.trim() : null,
      enabled: item.enabled !== false,
      description: typeof item.description === 'string' ? item.description : ''
    })
  }
  return plan
}

// ---------------------------------------------------------------- AI 按钮的可用条件（v1.1.1 G7）

/**
 * 发起一次 AI 生成之前，使用中的供应商够不够格。
 * 只看「存在、已启用、选了模型」三件事；没通过「测试生成」只给弱提示、不禁用（V1.1.1-TASKS §4 G7）。
 * 不再看 onboarding.provider_ready：它要求最近一次测试是「测试生成」且通过，只测过连接的供应商会被误拦。
 */
export interface AiProviderGate {
  /** 非 null 时禁用按钮，文案直接显示 */
  blocked: string | null
  /** 没通过「测试生成」时的弱提示；按钮仍可点 */
  hint: string | null
  /** 提示里要不要带去供应商页的入口 */
  linkToProviders: boolean
}

export const AI_PROVIDER_UNTESTED_HINT = '使用中的供应商还没测试过生成，失败时请先去测试'

/**
 * active 的三种取值：undefined = 不知道（列表读取失败或旧后端没有 active 字段），null = 确实没有使用中的供应商。
 * 不知道时不拦：按钮照常可点，失败由后端的具体错误说明。
 */
export function aiProviderGate(active: ProviderConfig | null | undefined): AiProviderGate {
  if (active === undefined) return { blocked: null, hint: null, linkToProviders: false }
  if (active === null) return { blocked: '还没有使用中的模型供应商，先到供应商页配置一个', hint: null, linkToProviders: true }
  const name = active.name || active.id
  if (active.enabled === false) return { blocked: `使用中的供应商「${name}」已停用，先到供应商页启用`, hint: null, linkToProviders: true }
  if (!active.selected_model?.trim()) return { blocked: `使用中的供应商「${name}」还没选模型，先到供应商页选一个`, hint: null, linkToProviders: true }
  // G7 的弱提示只看生成测试这一项（D10）：之后再测连接不会把它盖掉
  const tested = active.last_tests?.generation?.ok === true
  return { blocked: null, hint: tested ? null : AI_PROVIDER_UNTESTED_HINT, linkToProviders: !tested }
}

/**
 * K6 之后上游失败都带 details.reason（docs/API-ERROR-CONTRACT.md「K6 上游兼容层」）。
 * 已知取值给中文，未登记的原样显示，不猜原因；禁止笼统的「无法识别」（V1.1.1-TASKS §0.2）。
 * 截断错误（UPSTREAM_OUTPUT_TRUNCATED）的主文案归 G9，在 errors.ts 里登记；这里只补 finish_reason 原值。
 */
export const UPSTREAM_REASON_COPY: Record<string, string> = {
  empty_content: '模型只给了思考过程或空回答，没有正文',
  stream_interrupted: '流式连接在模型说完之前断开了',
  content_filter: '供应商的安全过滤拦下了这次回答',
  finish_reason: '模型以不支持的方式结束（例如要求调用工具）',
  content_type: '回复的正文既不是文字也不是文字块',
  no_choices: '回复里没有 choices',
  no_message: '回复里没有消息内容',
  malformed_frame: '流式回复里有一帧不是 JSON',
  not_json: '回复不是 JSON',
  upstream_error: '回复里带了错误信息，但没有可识别的状态码',
  http_status: '供应商返回了非成功的 HTTP 状态',
  too_large: '回复超过了大小上限',
  encoding: '回复不是合法的 UTF-8 文本',
  protocol: 'HTTP 协议层出错',
  credential_echo: '回复里出现了密钥，已整段丢弃',
  model_list: '模型列表格式不对（缺 data 数组或模型 ID 不合法）',
  json_parse: '模型的回复不是合法的 JSON，自动重试一次后仍然不是',
  // N12 生图兼容层（K19a）
  image_url: '生图供应商返回的图片地址不是 https',
  image_redirect: '下载图片时被重定向到别的地方，或者重定向太多次',
  image_download: '下载生成的图片失败',
  image_decode: '返回的不是能打开的 PNG / JPEG / WebP 图片',
  no_image: '生图供应商的回复里没有图片',
  image_test_required: '这份配置还没有通过「测试生成一张」里的 images/generations',
  // N12 第三稿 D23（K25）：画图失败分三类——自己的总时限、上游超时、连接断开
  deadline: '超过了 3 分钟的总时限还没画完',
  upstream_timeout: '生图供应商或中转站自己超时了（返回 408 / 504 / 524）',
  read_timeout: '等供应商返回结果时超时',
  write_timeout: '上传参考图时超时',
  connect_timeout: '连接供应商超时',
  pool_timeout: '同时进行的请求太多，排队超时',
  remote_protocol: '供应商在返回结果前断开了连接',
  connect_error: '连不上供应商',
  read_error: '读取供应商的回复时连接断了',
  write_error: '上传参考图时连接断了',
  proxy_error: '代理出错',
  transport_error: '网络传输出错'
}

export function failureReasonText(failure: RequestFailure): string {
  const details = failure.details ?? {}
  const parts: string[] = []
  const reason = typeof details.reason === 'string' ? details.reason : ''
  if (reason) parts.push(UPSTREAM_REASON_COPY[reason] ?? `原因：${reason}`)
  if (typeof details.finish_reason === 'string') parts.push(`结束原因 ${details.finish_reason}`)
  const upstream = upstreamNote(failure)
  if (upstream) parts.push(upstream)
  return parts.join('；')
}
