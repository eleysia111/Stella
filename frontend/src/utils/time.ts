/**
 * 项目时区固定为 Asia/Shanghai，与运行机器的系统时区无关（开发机在洛杉矶）。
 * 所有面向用户的日期显示与按日 / 月分组都经过这里，不直接用 Date 的本地时区方法。
 */
export const PROJECT_TIME_ZONE = 'Asia/Shanghai'

const partsFormatter = new Intl.DateTimeFormat('en-US', {
  timeZone: PROJECT_TIME_ZONE,
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: 'numeric',
  minute: 'numeric',
  second: 'numeric',
  hourCycle: 'h23'
})

export interface ProjectDateParts {
  year: number
  month: number
  day: number
  hour: number
  minute: number
  second: number
}

/** 把时间点换算为项目时区下的年月日时分秒（month 从 1 开始）。 */
export function projectDateParts(date: Date): ProjectDateParts {
  const parts: Record<string, number> = {}
  for (const part of partsFormatter.formatToParts(date)) {
    if (part.type !== 'literal') parts[part.type] = Number(part.value)
  }
  return {
    year: parts.year,
    month: parts.month,
    day: parts.day,
    hour: parts.hour,
    minute: parts.minute,
    second: parts.second
  }
}

/** 项目时区下的日期时间；默认 24 小时制，可传入其余格式选项。 */
export function formatProjectDateTime(
  date: Date,
  options: Intl.DateTimeFormatOptions = { hour12: false }
): string {
  return date.toLocaleString('zh-CN', { ...options, timeZone: PROJECT_TIME_ZONE })
}

/** 项目时区下的日期（不含时间）。 */
export function formatProjectDate(date: Date): string {
  return date.toLocaleDateString('zh-CN', { timeZone: PROJECT_TIME_ZONE })
}

/** Asia/Shanghai 没有夏令时，偏移恒为 +08:00 */
export const PROJECT_UTC_OFFSET = '+08:00'

/** 项目时区下某一天（YYYY-MM-DD）的起止时刻，带偏移，可直接交给后端 */
export function projectDayBounds(day: string): { start: string; end: string } {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) throw new Error(`projectDayBounds expects YYYY-MM-DD, got "${day}"`)
  return { start: `${day}T00:00:00${PROJECT_UTC_OFFSET}`, end: `${day}T23:59:59${PROJECT_UTC_OFFSET}` }
}

/** 时长（秒）→「2 天 3 小时」「5 分钟」；负数或非数字给「—」 */
export function formatDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return '—'
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  if (days > 0) return `${days} 天 ${hours} 小时`
  if (hours > 0) return `${hours} 小时 ${minutes} 分钟`
  return `${Math.max(minutes, 0)} 分钟`
}
