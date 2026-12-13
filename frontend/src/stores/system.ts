/**
 * 系统状态 Store：健康检查（R4）、统计（R5）、系统状态与重启（N5）。
 *
 * 三个来源各自记录错误，互不连坐：某一项读取失败只让对应卡片进入错误态。
 * 重启放在这里而不是页面里：控制台、角色工作室、供应商中心都有「立即重启服务」，共用同一个任务。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { statusService, type SystemHealth, type SystemStats } from '@/api/status'
import { systemService, type SystemState } from '@/api/system'
import { requestFailure, type RequestFailure } from '@/api/response'
import { pollJob, type JobPollError, type JobState } from '@/utils/jobs'
import { summarizeHealth } from '@/utils/console'

export type RestartPhase = 'idle' | 'running' | 'succeeded' | 'failed' | 'timeout'

export const useSystemStore = defineStore('system', () => {
  const health = ref<SystemHealth | null>(null)
  const healthError = ref<RequestFailure | null>(null)
  const healthLoading = ref(false)
  const lastUpdateTime = ref<Date | null>(null)

  const stats = ref<SystemStats | null>(null)
  const statsError = ref<RequestFailure | null>(null)

  const state = ref<SystemState | null>(null)
  const stateError = ref<RequestFailure | null>(null)
  const stateLoading = ref(false)

  const restartPhase = ref<RestartPhase>('idle')
  const restartJob = ref<JobState | null>(null)
  const restartEstimate = ref<number | null>(null)
  const restartError = ref<RequestFailure | null>(null)

  const healthSummary = computed(() => summarizeHealth(health.value, Boolean(healthError.value)))
  const pendingRestart = computed(() => state.value?.pending_restart ?? [])
  const setupRequired = computed(() => state.value?.setup_required === true)
  /** D24 §6.1：数据升级失败，渠道和后台任务都没启动，角色数据接口回 503 */
  const dataUpgradeFailed = computed(() => state.value?.data_upgrade?.state === 'failed')

  async function checkHealth() {
    healthLoading.value = true
    try {
      health.value = await statusService.getHealth()
      healthError.value = null
      lastUpdateTime.value = new Date()
    } catch (error) {
      healthError.value = requestFailure(error)
    } finally {
      healthLoading.value = false
    }
  }

  async function fetchStats() {
    try {
      stats.value = await statusService.getStats()
      statsError.value = null
    } catch (error) {
      statsError.value = requestFailure(error)
    }
  }

  async function fetchState() {
    stateLoading.value = true
    try {
      state.value = await systemService.getState()
      stateError.value = null
    } catch (error) {
      stateError.value = requestFailure(error)
    } finally {
      stateLoading.value = false
    }
  }

  async function refresh() {
    await Promise.all([checkHealth(), fetchStats(), fetchState()])
  }

  /**
   * 发起重启并轮询到终态，返回最终阶段；失败信息在 restartJob / restartError 里。
   * 同一时间只允许一个重启任务，重复调用直接返回当前阶段。
   */
  async function restart(): Promise<RestartPhase> {
    if (restartPhase.value === 'running') return restartPhase.value
    restartPhase.value = 'running'
    restartJob.value = null
    restartError.value = null
    restartEstimate.value = null
    try {
      const accepted = await systemService.restart()
      restartEstimate.value = accepted.estimated_seconds
      const final = await pollJob(signal => systemService.getJob(accepted.job_id, signal), {
        onProgress: job => { restartJob.value = job }
      })
      restartJob.value = final
      restartPhase.value = final.status === 'succeeded' ? 'succeeded' : 'failed'
    } catch (error) {
      if ((error as JobPollError).code === 'JOB_POLL_TIMEOUT') {
        restartPhase.value = 'timeout'
      } else {
        restartError.value = requestFailure(error)
        restartPhase.value = 'failed'
      }
    }
    // 不论成败都重读：成功时 pending_restart 已清空，失败回滚后也可能变化
    await Promise.all([fetchState(), checkHealth()])
    return restartPhase.value
  }

  function resetRestart() {
    if (restartPhase.value === 'running') return
    restartPhase.value = 'idle'
    restartJob.value = null
    restartError.value = null
    restartEstimate.value = null
  }

  return {
    health,
    healthError,
    healthLoading,
    lastUpdateTime,
    healthSummary,
    stats,
    statsError,
    state,
    stateError,
    stateLoading,
    pendingRestart,
    setupRequired,
    dataUpgradeFailed,
    restartPhase,
    restartJob,
    restartEstimate,
    restartError,
    checkHealth,
    fetchStats,
    fetchState,
    refresh,
    restart,
    resetRestart
  }
})
