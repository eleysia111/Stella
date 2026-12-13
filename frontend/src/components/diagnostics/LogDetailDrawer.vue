<template>
  <StellaDrawer :visible="entry !== null" title="日志详情" size="520px" @update:visible="value => !value && emit('close')">
    <div v-if="entry" class="log-detail">
      <StellaKeyValue :items="items" :columns="2" />
      <StellaCodeBlock :code="json" language="json" max-height="480px" aria-label="完整日志 JSON" />
    </div>
  </StellaDrawer>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaCodeBlock, StellaDrawer, StellaKeyValue, type StellaKeyValueItem } from '@/components/ui'
import { LOG_LEVEL_LABELS, LOG_SOURCE_LABELS, auditActionLabel, type LogEntry } from '@/api/diagnostics'
import { AI_FAILURE_EVENTS, aiFailureStepLabel, describeFieldPath, runtimeEventLabel } from '@/api/logEventLabels'
import { fieldLabel } from '@/components/studio/generation/labels'
import { formatProjectDateTime } from '@/utils/time'
import { MEDIA_LOG_EVENTS, mediaReasonText } from '@/utils/inboundMedia'
import { sendLogItems } from '@/utils/sendDiagnostics'
import { logDetailMessage } from '@/utils/logDetailText'

const props = defineProps<{ entry: LogEntry | null }>()
const emit = defineEmits<{ close: [] }>()

function fullTime(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : formatProjectDateTime(date)
}

const items = computed<StellaKeyValueItem[]>(() => {
  const entry = props.entry
  if (!entry) return []
  const common: StellaKeyValueItem[] = [
    { label: '时间', value: fullTime(entry.occurred_at), mono: true },
    { label: '编号', value: entry.id, mono: true }
  ]
  if (entry.stream === 'audit') {
    return [
      ...common,
      { label: '类型', value: '操作日志' },
      { label: '动作', value: auditActionLabel(entry.action) },
      // D26：自然收尾为什么不回、为什么改判
      ...detailNote(entry.action, entry.detail),
      ...sendLogItems(entry.action, entry.detail)
    ]
  }
  return [
    ...common,
    // 原始事件名在下方的完整 JSON 里
    { label: '事件', value: runtimeEventLabel(entry.message) },
    // G29：事件名说不清时补一句说明；原始 reason / step 仍在下方 JSON 里
    ...detailNote(entry.message, entry.detail),
    { label: '来源', value: LOG_SOURCE_LABELS[entry.source] ?? entry.source },
    { label: '级别', value: LOG_LEVEL_LABELS[entry.level] },
    { label: 'request_id', value: entry.request_id, mono: true, copyable: true },
    ...aiFailureItems(entry.message, entry.detail),
    ...mediaFailureItems(entry.message, entry.detail),
    // G28：发送停在哪一步、哪项检查没通过、核对结果；原始值仍在下方 JSON 里
    ...sendLogItems(entry.message, entry.detail)
  ]
})

/** D13：生成链与笔记本 AI 失败时，把步骤和出错的字段写成中文；原始值仍在下方 JSON 里 */
function aiFailureItems(message: string, detail: Record<string, unknown>): StellaKeyValueItem[] {
  if (!AI_FAILURE_EVENTS.has(message)) return []
  const items: StellaKeyValueItem[] = []
  const step = aiFailureStepLabel(message, detail.step)
  if (step) items.push({ label: '步骤', value: step })
  if (typeof detail.field === 'string' && detail.field) items.push({ label: '出错的地方', value: describeFieldPath(detail.field, fieldLabel) })
  if (typeof detail.attempt === 'number') items.push({ label: '第几次生成', value: detail.attempt, mono: true })
  return items
}

function detailNote(message: string, detail: Record<string, unknown>): StellaKeyValueItem[] {
  const text = logDetailMessage(message, detail)
  return text ? [{ label: '说明', value: text }] : []
}

/** G26：表情、照片没读到时把 reason 写成中文；原始值仍在下方 JSON 里 */
function mediaFailureItems(message: string, detail: Record<string, unknown>): StellaKeyValueItem[] {
  if (!MEDIA_LOG_EVENTS.has(message) || typeof detail.reason !== 'string') return []
  return [{ label: '原因', value: mediaReasonText(detail.reason) }]
}

const json = computed(() => (props.entry ? JSON.stringify(props.entry, null, 2) : ''))
</script>

<style scoped>
.log-detail {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}
</style>
