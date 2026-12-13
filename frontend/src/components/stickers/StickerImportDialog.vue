<template>
  <StellaModal :visible="visible" title="导入表情包" width="640px" @update:visible="value => !value && close()">
    <div class="sticker-import">
      <!-- 选好文件后先确认：列出这批有几个文件，「自动打标签」开关紧挨着「开始导入」，确认后才上传 -->
      <template v-if="!job && pending">
        <div class="sticker-import__chosen">
          <p class="sticker-import__count">这次选了 {{ pending.length }} 个文件</p>
          <p class="sticker-import__names">{{ pendingNames }}</p>
        </div>
        <div class="sticker-import__tagging">
          <StellaSwitch v-model="autoTag" label="导入后自动打标签" :disabled="starting" />
          <p class="sticker-import__note">{{ taggingNote }}</p>
        </div>
        <StellaAlert v-if="startError" type="error" :title="startError" />
      </template>

      <template v-else-if="!job">
        <p class="sticker-import__note">选好文件后，下一步可以决定要不要自动打标签，确认后才开始导入。</p>
        <StellaUpload
          :model-value="null"
          multiple
          directory
          accept=".gif,.png,.jpg,.jpeg,.webp"
          :max-size="STICKER_LIMITS.fileBytes"
          :loading="starting"
          loading-text="正在上传……"
          :error="batchError"
          placeholder="把表情图片拖到这里，或点击选择（可以多选）"
          :limit-hint="`GIF / PNG / JPEG / WebP，一次最多 ${STICKER_LIMITS.files} 个，单个不超过 32 MB。按文件内容识别格式，不看扩展名。`"
          @select="choose"
        />
        <p class="sticker-import__note">图片只存在这台电脑上，属于{{ roleName }}，别的伴侣看不到。</p>
      </template>

      <template v-else>
        <div class="sticker-import__progress" role="status">
          <StellaSpinner v-if="job.status === 'running'" size="sm" />
          <span>{{ progressText }}</span>
        </div>
        <StellaAlert v-if="pollError" type="warning" :title="pollError.message" :description="pollError.hint ?? '已经入库的表情不受影响，可以关掉这个窗口刷新表情墙。'" />
        <StellaAlert v-if="job.status !== 'running'" :type="summary.rejected || summary.collectOnly || summary.untagged ? 'warning' : 'success'" :title="job.status === 'cancelled' ? '已停止导入' : '导入完成'" :description="summaryText(summary)" />
        <ul class="sticker-import__rows" aria-label="每个文件的结果">
          <li v-for="item in job.items" :key="item.index" class="sticker-import__row">
            <span class="sticker-import__name" :title="nameOf(item)">{{ nameOf(item) }}</span>
            <StellaBadge v-if="toneOf(item)" :status="toneOf(item)!" :text="importItemText(item)" />
            <StellaBadge v-else :text="importItemText(item)" />
          </li>
        </ul>
      </template>
    </div>

    <template #footer>
      <template v-if="!job && pending">
        <StellaButton variant="ghost" :disabled="starting" @click="unchoose">重新选择</StellaButton>
        <StellaButton variant="primary" :loading="starting" @click="start(pending)">开始导入（{{ pending.length }} 个）</StellaButton>
      </template>
      <StellaButton v-if="job?.status === 'running'" variant="ghost" :loading="cancelling" @click="cancel">停止导入</StellaButton>
      <StellaButton v-if="job && job.status !== 'running'" @click="reset">再导入一批</StellaButton>
      <StellaButton v-if="job || !pending" :variant="job && job.status !== 'running' ? 'primary' : 'secondary'" @click="close">{{ job?.status === 'running' ? '在后台继续' : '关闭' }}</StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { StellaAlert, StellaBadge, StellaButton, StellaModal, StellaSpinner, StellaSwitch, StellaUpload } from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  batchProblem,
  importItemText,
  STICKER_LIMITS,
  stickersService,
  summarizeImport,
  summaryText,
  type ImportItem,
  type ImportJob,
  type TaggingCapability
} from '@/api/stickers'

/**
 * 一键导入（N11 §3、§4；§2.2 第 4、5、6 条）：
 * - 拖入或选择多个文件、或选一个文件夹（只读这一层）；超过 50 个整批不开始，说清这次拖了几个
 * - 选好文件先停在确认页：列出这批几个文件，「导入后自动打标签」开关紧挨「开始导入」（默认沿用上一次，
 *   后端 import_preferences），写明帧图发给哪个供应商；确认后才上传
 * - 每个文件一行：识别中 → 已入库 / 重复 / 只能收藏 / 被拒（原因）；结束后汇总
 * 关掉窗口不打断后端任务（「在后台继续」），表情墙在关闭和完成时刷新。
 */
const props = defineProps<{ visible: boolean; roleId: string; roleName: string; tagging: TaggingCapability | null; autoTagDefault: boolean }>()
const emit = defineEmits<{ 'update:visible': [value: boolean]; changed: [] }>()

const POLL_MS = 800

const autoTag = ref(props.autoTagDefault)
const starting = ref(false)
const cancelling = ref(false)
const batchError = ref('')
const job = ref<ImportJob | null>(null)
const names = ref<string[]>([])
const pollError = ref<RequestFailure | null>(null)
/** 已选、还没上传的这一批 */
const pending = ref<File[] | null>(null)
const startError = ref('')
let timer: ReturnType<typeof setTimeout> | null = null
let controller: AbortController | null = null

watch(() => props.visible, open => {
  if (open && !job.value) autoTag.value = props.autoTagDefault
})

const taggingNote = computed(() => {
  const capability = props.tagging
  if (!autoTag.value) return '关掉后这批表情都进「待打标签」，之后可以在表情墙里一张张打，或者点「AI 重新打标签」。'
  if (!capability?.provider_id) return '现在没有使用中的供应商，导入后需要手动打标签。'
  if (capability.image_input === 'unsupported') return `「${capability.provider_name ?? capability.provider_id}」不能看图，导入后需要手动打标签。`
  return `会把每张图的首帧和中间帧（缩小后）发给「${capability.provider_name ?? capability.provider_id}」，让它按固定的情绪和场景词表打标签。不会发给别的供应商。`
})

const pendingNames = computed(() => {
  const list = pending.value ?? []
  const shown = list.slice(0, 8).map(file => file.name).join('、')
  return list.length > 8 ? `${shown} 等` : shown
})

const summary = computed(() => summarizeImport(job.value?.items ?? []))
const progressText = computed(() => {
  const value = job.value
  if (!value) return ''
  return value.status === 'running' ? `正在处理第 ${Math.min(value.done + 1, value.total)} / ${value.total} 个` : `${value.total} 个文件已处理完`
})

const nameOf = (item: ImportItem) => item.filename ?? names.value[item.index] ?? `第 ${item.index + 1} 个文件`

function toneOf(item: ImportItem): 'success' | 'warning' | 'error' | 'info' | null {
  if (item.status === 'imported') return item.send_mode === 'untagged' ? 'warning' : 'success'
  if (item.status === 'collect_only' || item.status === 'duplicate') return 'warning'
  if (item.status === 'rejected') return 'error'
  if (item.status === 'processing') return 'info'
  return null
}

/** 选了文件：超过 50 个整批退回（不进确认页）；否则停在确认页，等用户看过开关再导入 */
function choose(files: File[]) {
  batchError.value = batchProblem(files.length) ?? ''
  startError.value = ''
  pending.value = batchError.value ? null : files
}

function unchoose() {
  pending.value = null
  startError.value = ''
}

async function start(files: File[]) {
  starting.value = true
  startError.value = ''
  try {
    const started = await stickersService.importFiles(props.roleId, files, autoTag.value)
    names.value = files.map(file => file.name)
    job.value = { job_id: started.job_id, status: 'running', total: started.total, done: 0, items: files.map((_, index) => ({ index, status: 'queued' })) }
    pending.value = null
    pollError.value = null
    schedule(0)
  } catch (error) {
    const failure = requestFailure(error)
    const count = failure.details?.count
    startError.value = failure.code === 'STICKER_IMPORT_TOO_MANY' && typeof count === 'number'
      ? batchProblem(count) ?? failure.message
      : [failure.message, failure.hint].filter(Boolean).join(' ')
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
    const next = await stickersService.importStatus(props.roleId, current.job_id, controller.signal)
    job.value = next
    pollError.value = null
    if (next.status === 'running') schedule(POLL_MS)
    else emit('changed')
  } catch (error) {
    if (isCanceled(error)) return
    const failure = requestFailure(error)
    pollError.value = failure
    // 任务随服务重启丢失（404）时不再轮询；其他错误稍后再试
    if (failure.code === 'STICKER_IMPORT_NOT_FOUND') {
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
    job.value = await stickersService.cancelImport(props.roleId, current.job_id)
    schedule(0)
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
  names.value = []
  batchError.value = ''
  pollError.value = null
  pending.value = null
  startError.value = ''
}

function close() {
  const running = job.value?.status === 'running'
  // 进行中关掉窗口：后端任务继续，表情墙先刷新一次；完成的批次关掉就清空
  if (!running) reset()
  else stopPolling()
  emit('changed')
  emit('update:visible', false)
}

/** 重新打开时如果还有进行中的任务，接着轮询 */
watch(() => props.visible, open => {
  if (open && job.value?.status === 'running') schedule(0)
})

onBeforeUnmount(stopPolling)
</script>

<style scoped>
.sticker-import {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.sticker-import__chosen,
.sticker-import__tagging {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding: var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
}

.sticker-import__count {
  margin: 0;
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.sticker-import__names {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  word-break: break-all;
}

.sticker-import__note {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.sticker-import__progress {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-text-secondary);
}

.sticker-import__rows {
  display: flex;
  flex-direction: column;
  max-height: 320px;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
}

.sticker-import__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
}

.sticker-import__row + .sticker-import__row {
  border-top: 1px solid var(--color-border-light);
}

.sticker-import__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-primary);
}
</style>
