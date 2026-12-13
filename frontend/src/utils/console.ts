/**
 * 控制台（规划 §5.1）的纯函数：入门清单、失效提醒、健康汇总。
 * 不依赖 Vue，便于契约测试直接加载。所有状态都来自后端字段，这里只做翻译，不推断。
 */

import type { OnboardingState } from '@/api/system'
import { HEALTH_KEYS, type HealthStatus, type SystemHealth } from '@/api/status'

export type OnboardingStepKey = 'backend' | 'provider' | 'role' | 'companion'

export interface OnboardingStep {
  key: OnboardingStepKey
  index: number
  title: string
  description: string
  status: 'done' | 'current' | 'todo' | 'blocked'
  blockedReason?: string
}

type StepFlag = 'backend_ok' | 'provider_ready' | 'role_ready' | 'companion_active'

const STEPS: { key: OnboardingStepKey; flag: StepFlag; title: string; description: string; requires: number[] }[] = [
  { key: 'backend', flag: 'backend_ok', title: '连接 Stella 服务', description: '桌面端需要连上本机的 Stella 服务才能读写数据。', requires: [] },
  { key: 'provider', flag: 'provider_ready', title: '配置模型供应商', description: '选一个供应商和模型，测试生成通过后由服务应用。', requires: [1] },
  { key: 'role', flag: 'role_ready', title: '准备一个角色', description: '使用内置角色、导入角色包，或自己新建一个。', requires: [1] },
  { key: 'companion', flag: 'companion_active', title: '启用伴侣', description: '从角色库里选一个角色，让她开始陪你。', requires: [2, 3] }
]

/**
 * 不强制顺序：每一步都可以操作。前置步骤没完成时标「未解锁」并写明要先完成哪一步；
 * 第一个可以直接做的未完成步骤标为「进行中」。
 */
export function onboardingSteps(state: OnboardingState): OnboardingStep[] {
  const done = STEPS.map(step => state[step.flag] === true)
  let currentAssigned = false
  return STEPS.map((step, position) => {
    const index = position + 1
    const base = { key: step.key, index, title: step.title, description: step.description }
    if (done[position]) return { ...base, status: 'done' as const }
    const missing = step.requires.filter(required => !done[required - 1])
    if (missing.length) {
      return {
        ...base,
        status: 'blocked' as const,
        blockedReason: `需要先完成第 ${missing.join('、')} 步`
      }
    }
    if (!currentAssigned) {
      currentAssigned = true
      return { ...base, status: 'current' as const }
    }
    return { ...base, status: 'todo' as const }
  })
}

export interface ConsoleReminder {
  key: OnboardingStepKey
  title: string
  description: string
}

const REMINDERS: Record<OnboardingStepKey, Omit<ConsoleReminder, 'key'>> = {
  backend: { title: 'Stella 服务连接异常', description: '数据可能不是最新的，检查连接设置。' },
  provider: { title: '模型供应商不可用', description: '使用中的供应商最近一次测试没有通过，或修改还没被服务应用。' },
  role: { title: '角色库里没有可启用的角色', description: '导入或新建一个角色。' },
  companion: { title: '没有运行中的伴侣', description: '从角色库里选一个角色启用。' }
}

/** 入门完成后，哪一步失效就在控制台顶部提醒，不退回入门页 */
export function consoleReminders(state: OnboardingState): ConsoleReminder[] {
  if (!state.complete) return []
  return STEPS.filter(step => state[step.flag] !== true).map(step => ({ key: step.key, ...REMINDERS[step.key] }))
}

export interface HealthSummary {
  status: 'ok' | 'warn' | 'error' | 'unknown'
  label: string
}

/**
 * 顶栏汇总灯：取已返回各项里最差的。
 * 后端没返回的项、unknown 项、offline 项不参与汇总；全都没有时为「状态未知」。
 * offline 表示这一项没有启用（比如缓存关着），不等于出了问题，计入会让顶栏常亮「部分异常」。
 * 必须的项（服务、数据库）真的不可用时，后端应给 error 而不是 offline。
 */
export function summarizeHealth(health: SystemHealth | null, failed: boolean): HealthSummary {
  if (failed) return { status: 'error', label: '无法读取状态' }
  if (!health) return { status: 'unknown', label: '状态未知' }
  const statuses = HEALTH_KEYS.map(key => health[key]?.status).filter(
    (status): status is HealthStatus => Boolean(status) && status !== 'unknown' && status !== 'offline'
  )
  if (!statuses.length) return { status: 'unknown', label: '状态未知' }
  if (statuses.includes('error')) return { status: 'error', label: '存在故障' }
  if (statuses.includes('warn')) return { status: 'warn', label: '部分异常' }
  return { status: 'ok', label: '服务正常' }
}
