/**
 * G40「升级说话方式」的新旧对照（K66 预览，D29 §5）。不依赖 Vue，契约测试直接转成 CommonJS 跑。
 *
 * 旧的是第 1 版 voice.yaml（三档），新的是第 2 版（五档 + 别扭）。第 1 版没有动心、恋人两档，
 * 运行时按「亲近」用（D29 §7 的旧映射）；别扭时第 1 版用内置提醒，上限取当前档和 40 字 × 3 条的较小值。
 */
import { BAND_LABELS, TENSE_LABEL, VOICE_BANDS_V2, type Band } from '@/utils/generationForms'

/** type 而不是 interface：StellaTable 的行是 Record<string, unknown>，interface 不能直接赋给它 */
export type VoiceCompareRow = {
  key: string
  band: string
  oldReminder: string
  newReminder: string
  oldLimit: string
  newLimit: string
  oldExamples: string
  newExamples: string
}

const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {}
const text = (value: unknown): string => (typeof value === 'string' && value.trim() ? value.trim() : '')
const lines = (value: unknown): string[] => (Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : [])

/** 「45 字 × 4 条」；读不出来时「—」 */
export function limitText(value: unknown): string {
  if (!Array.isArray(value) || value.length !== 2) return '—'
  const [chars, parts] = value
  return typeof chars === 'number' && typeof parts === 'number' ? `${chars} 字 × ${parts} 条` : '—'
}

/** 第 1 版没有的档位用亲近顶上（D29 §7） */
const OLD_FALLBACK: Partial<Record<Band, Band>> = { romantic_interest: 'close', confirmed_romance: 'close' }
const OLD_TENSE_LIMITS = [40, 3]

function examplesText(items: string[]): string {
  if (!items.length) return '没有范例'
  return items.join(' / ')
}

/** 五档 + 别扭的对照行 */
export function voiceCompareRows(oldVoice: unknown, newVoice: unknown): VoiceCompareRow[] {
  const old = record(oldVoice)
  const next = record(newVoice)
  const oldReminders = record(old.band_reminders)
  const oldLimits = record(old.limits)
  const oldExamples = record(old.tone_examples)
  const newReminders = record(next.band_reminders)
  const newLimits = record(next.limits)
  const newExamples = record(next.tone_examples)

  const rows: VoiceCompareRow[] = VOICE_BANDS_V2.map(band => {
    const fallback = OLD_FALLBACK[band]
    const source = fallback ?? band
    const borrowed = fallback ? `（没有这一档，用${BAND_LABELS[fallback]}的）` : ''
    return {
      key: band,
      band: BAND_LABELS[band],
      oldReminder: text(oldReminders[source]) ? `${text(oldReminders[source])}${borrowed}` : `—${borrowed}`,
      newReminder: text(newReminders[band]) || '—',
      oldLimit: limitText(oldLimits[source]),
      newLimit: limitText(newLimits[band]),
      oldExamples: fallback ? `同${BAND_LABELS[fallback]}` : examplesText(lines(oldExamples[band])),
      newExamples: examplesText(lines(newExamples[band]))
    }
  })

  const tense = record(next.tense)
  rows.push({
    key: 'tense',
    band: TENSE_LABEL,
    oldReminder: '内置的通用提醒',
    newReminder: text(tense.reminder) || '—',
    oldLimit: `${limitText(OLD_TENSE_LIMITS)}（和当前档取较小）`,
    newLimit: `${limitText(tense.limits)}（和当前档取较小）`,
    oldExamples: '—',
    newExamples: '—'
  })
  return rows
}

/** 「不要这样说 → 要这样说」的条数，旧版没有就是 0 */
export function avoidPreferCount(voice: unknown): number {
  const rows = record(voice).avoid_prefer
  return Array.isArray(rows) ? rows.length : 0
}
