/**
 * 后台任务轮询（返工文档 N2 / N5：`GET /v1/system/jobs/{job_id}`）。
 * 切换伴侣、重启都是 202 + job_id，前端按这里轮询到终态。
 *
 * - 终态：succeeded / failed。failed 不抛异常，原样返回，由页面展示 stage_label、error、rolled_back。
 * - 单次请求失败按退避重试，连续失败 maxConsecutiveErrors 次才放弃并抛出最后一次错误。
 * - 超过 timeoutMs 抛 JOB_POLL_TIMEOUT；任务本身可能仍在后端运行，页面要提示「仍在后台进行」。
 *
 * 本文件不依赖 Vue / axios，getJob 由调用方注入。
 */

export type JobStatus = 'pending' | 'running' | 'succeeded' | 'failed'

export interface JobState {
  job_id?: string
  /** N2 契约 §7：restart | role_activation */
  kind?: 'restart' | 'role_activation'
  status: JobStatus
  stage?: string
  stage_label?: string
  error?: { code: string; message?: string } | null
  rolled_back?: boolean
}

export interface PollJobOptions {
  intervalMs?: number
  maxIntervalMs?: number
  timeoutMs?: number
  maxConsecutiveErrors?: number
  signal?: AbortSignal
  onProgress?: (state: JobState) => void
  /** 测试注入 */
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>
  now?: () => number
}

export interface JobPollError extends Error {
  code: 'JOB_POLL_TIMEOUT' | 'JOB_POLL_ABORTED'
  lastState: JobState | null
}

function defaultSleep(ms: number, signal?: AbortSignal) {
  return new Promise<void>(resolve => {
    if (signal?.aborted) return resolve()
    const timer = setTimeout(resolve, ms)
    signal?.addEventListener('abort', () => {
      clearTimeout(timer)
      resolve()
    }, { once: true })
  })
}

function pollError(code: JobPollError['code'], message: string, lastState: JobState | null): JobPollError {
  return Object.assign(new Error(message), { code, lastState })
}

export function isTerminal(state: JobState) {
  return state.status === 'succeeded' || state.status === 'failed'
}

export async function pollJob(
  getJob: (signal?: AbortSignal) => Promise<JobState>,
  options: PollJobOptions = {}
): Promise<JobState> {
  const {
    intervalMs = 1000,
    maxIntervalMs = 5000,
    timeoutMs = 180000,
    maxConsecutiveErrors = 3,
    signal,
    onProgress,
    sleep = defaultSleep,
    now = Date.now
  } = options

  const startedAt = now()
  let lastState: JobState | null = null
  let errors = 0
  let delay = intervalMs

  for (;;) {
    if (signal?.aborted) throw pollError('JOB_POLL_ABORTED', 'Job polling aborted', lastState)
    try {
      const state = await getJob(signal)
      errors = 0
      // 状态或阶段变化时才通知，避免同一阶段每秒重绘
      if (!lastState || lastState.status !== state.status || lastState.stage !== state.stage) onProgress?.(state)
      lastState = state
      if (isTerminal(state)) return state
      delay = intervalMs
    } catch (error) {
      if (signal?.aborted) throw pollError('JOB_POLL_ABORTED', 'Job polling aborted', lastState)
      errors++
      if (errors >= maxConsecutiveErrors) throw error
      delay = Math.min(maxIntervalMs, delay * 2)
    }
    if (now() - startedAt >= timeoutMs) {
      throw pollError('JOB_POLL_TIMEOUT', `Job did not finish within ${timeoutMs}ms`, lastState)
    }
    await sleep(delay, signal)
  }
}
