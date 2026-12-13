import { onBeforeUnmount, ref } from 'vue'
import { systemService } from '@/api/system'
import type { JobAccepted } from '@/api/system'
import { requestFailure, type RequestFailure } from '@/api/response'
import { pollJob, type JobPollError, type JobState } from '@/utils/jobs'

/**
 * 渠道启用 / 重启是 202 + job_id（N8 §4.2 restart，N2 生命周期任务），按 `GET /v1/system/jobs/{id}` 轮询到终态。
 * 任务失败不抛异常：返回 failed 的任务，由页面展示 error.code 与 stage_label。
 */
export function useChannelJob() {
  const running = ref(false)
  const stage = ref('')
  const failure = ref<RequestFailure | null>(null)
  let abort: AbortController | null = null

  async function run(start: () => Promise<JobAccepted>): Promise<JobState | null> {
    abort?.abort()
    const controller = (abort = new AbortController())
    running.value = true
    stage.value = '正在提交'
    failure.value = null
    try {
      const accepted = await start()
      stage.value = '正在启动微信渠道'
      const final = await pollJob(signal => systemService.getJob(accepted.job_id, signal), {
        intervalMs: 500,
        timeoutMs: 120000,
        signal: controller.signal,
        onProgress: state => { if (state.stage_label) stage.value = state.stage_label }
      })
      if (final.status === 'failed') {
        failure.value = requestFailure(Object.assign(new Error('job failed'), { code: final.error?.code ?? 'CHANNEL_START_FAILED' }))
      }
      return final
    } catch (error) {
      if ((error as JobPollError).code === 'JOB_POLL_ABORTED' || controller.signal.aborted) return null
      failure.value = requestFailure(error)
      return null
    } finally {
      if (abort === controller) running.value = false
    }
  }

  onBeforeUnmount(() => abort?.abort())

  return { running, stage, failure, run }
}
