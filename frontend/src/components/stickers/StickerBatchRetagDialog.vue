<template>
  <StellaModal :visible="visible" title="一键打标签" width="560px" @update:visible="value => !value && close()">
    <div class="batch-retag">
      <p class="batch-retag__note">{{ targetNote }}</p>

      <div v-if="starting && !job" class="batch-retag__starting" role="status">
        <StellaSpinner size="sm" />
        <span>正在开始……</span>
      </div>
      <StellaAlert v-if="startError" type="error" :title="startError.message" :description="startError.hint" />

      <template v-if="job">
        <StellaProgress
          :value="job.done"
          :max="job.total"
          label="打标签进度"
          :text="progressText"
          :status="job.status === 'running' ? 'normal' : summary.failed || job.status === 'failed' ? 'error' : 'done'"
        />
        <StellaAlert v-if="pollError" type="warning" :title="pollError.message" :description="pollError.hint ?? '已经打好的标签不受影响，可以关掉这个窗口刷新表情墙。'" />
        <StellaAlert
          v-if="job.status !== 'running'"
          :type="job.status === 'failed' ? 'error' : summary.failed || summary.untouched ? 'warning' : 'success'"
          :title="FINISHED_TITLE[job.status] ?? '打标签完成'"
          :description="summaryText"
        />
      </template>
    </div>

    <template #footer>
      <StellaButton v-if="job?.status === 'running'" variant="ghost" :loading="cancelling" @click="cancel">停止</StellaButton>
      <StellaButton v-if="startError && !job" variant="secondary" :loading="starting" @click="start">重试</StellaButton>
      <StellaButton :variant="job && job.status !== 'running' ? 'primary' : 'secondary'" @click="close">{{ job?.status === 'running' ? '在后台继续' : '关闭' }}</StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { StellaAlert, StellaButton, StellaModal, StellaProgress, StellaSpinner } from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  batchRetagSummaryText,
  stickersService,
  summarizeBatchRetag,
  type BatchRetagJob,
  type BatchRetagTarget,
  type TaggingCapability
} from '@/api/stickers'

/**
 * v1.2 G35 一键打标签（K46 batch-retag）：打开就开始，结果直接保存（Q25），不再逐张确认。
 * - 进度条按已处理张数走，可以停止；关掉窗口不打断后端任务（「在后台继续」），重新打开接着轮询
 * - 结束后汇总：几张打好了、几张失败及原因（按原因分组计数）、几张没处理（停止或中断时没轮到的）
 * - 供应商不能看图时入口已禁用；万一后端仍回 409 STICKER_TAGGING_UNAVAILABLE / STICKER_JOB_BUSY，原样显示错误文案
 */
const props = defineProps<{
  visible: boolean
  roleId: string
  /** 打开时要处理的范围；null 表示没有要开始的（只是重新打开看进行中的任务） */
  target: BatchRetagTarget | null
  /** 这次大约有几张，用于开始前的说明 */
  count: number
  tagging: TaggingCapability | null
}>()
const emit = defineEmits<{ 'update:visible': [value: boolean]; changed: []; running: [value: boolean] }>()

const POLL_MS = 800
const FINISHED_TITLE: Partial<Record<BatchRetagJob['status'], string>> = {
  done: '打标签完成',
  cancelled: '已停止打标签',
  failed: '打标签中途出错了，已经打好的都已保存'
}

const job = ref<BatchRetagJob | null>(null)
const starting = ref(false)
const cancelling = ref(false)
const startError = ref<RequestFailure | null>(null)
const pollError = ref<RequestFailure | null>(null)
let timer: ReturnType<typeof setTimeout> | null = null
let controller: AbortController | null = null

const providerName = computed(() => props.tagging?.provider_name ?? props.tagging?.provider_id ?? '使用中的供应商')
const targetNote = computed(() => {
  const scope = props.target && 'untagged' in props.target ? `全部待打标签的 ${props.count} 张` : `选中的 ${props.count} 张`
  return `给${scope}打标签：把每张图的首帧和中间帧（缩小后）发给「${providerName.value}」，按固定的情绪和场景词表打，结果直接保存。原来的情绪和场景会被替换，名字也换成 AI 起的（你手动改过的名字不动）。`
})

const summary = computed(() => summarizeBatchRetag(job.value ?? { items: [] }))
const summaryText = computed(() => batchRetagSummaryText(summary.value))
const progressText = computed(() => {
  const value = job.value
  if (!value) return ''
  const failed = value.failed ? `，${value.failed} 张失败` : ''
  return value.status === 'running' ? `已处理 ${value.done} / ${value.total} 张${failed}` : `${value.done} / ${value.total} 张已处理${failed}`
})

watch(() => job.value?.status === 'running', running => emit('running', running), { immediate: true })

async function start() {
  const target = props.target
  if (!target) return
  starting.value = true
  startError.value = null
  try {
    const started = await stickersService.batchRetag(props.roleId, target)
    job.value = { job_id: started.job_id, status: 'running', total: started.total, done: 0, failed: 0, items: [] }
    pollError.value = null
    schedule(0)
  } catch (error) {
    startError.value = requestFailure(error)
  } finally {
    starting.value = false
  }
}

function schedule(delay: number) {
  if (timer) clearTimeout(timer)
  timer = setTimeout(poll, delay)
}

async function poll() {
  const current = job.value
  if (!current) return
  controller = new AbortController()
  try {
    const next = await stickersService.batchRetagStatus(props.roleId, current.job_id, controller.signal)
    job.value = next
    pollError.value = null
    if (next.status === 'running') schedule(POLL_MS)
    else emit('changed')
  } catch (error) {
    if (isCanceled(error)) return
    const failure = requestFailure(error)
    pollError.value = failure
    // 任务随服务重启丢失（404）时不再轮询；其他错误稍后再试
    if (failure.code === 'STICKER_JOB_NOT_FOUND') {
      job.value = { ...current, status: 'cancelled' }
      emit('changed')
    } else schedule(POLL_MS * 4)
  }
}

async function cancel() {
  const current = job.value
  if (!current) return
  cancelling.value = true
  try {
    job.value = await stickersService.cancelBatchRetag(props.roleId, current.job_id)
    emit('changed')
  } catch (error) {
    pollError.value = requestFailure(error)
  } finally {
    cancelling.value = false
  }
}

function stopPolling() {
  if (timer) clearTimeout(timer)
  timer = null
  controller?.abort()
  controller = null
}

function reset() {
  stopPolling()
  job.value = null
  startError.value = null
  pollError.value = null
}

function close() {
  if (job.value?.status === 'running') stopPolling()
  else reset()
  emit('changed')
  emit('update:visible', false)
}

watch(() => props.visible, open => {
  if (!open) return
  if (job.value?.status === 'running') schedule(0)
  else {
    reset()
    void start()
  }
})

onBeforeUnmount(stopPolling)
</script>

<style scoped>
.batch-retag {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.batch-retag__note {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.batch-retag__starting {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-text-secondary);
}
</style>
