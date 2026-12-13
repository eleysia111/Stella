<template>
  <StellaGlassCard title="导出" padding="lg">
    <div class="export">
      <div class="export__field">
        <span class="export__label">范围</span>
        <StellaSegmented v-model="source" :options="SOURCE_OPTIONS" ariaLabel="导出范围" />
      </div>

      <div class="export__field">
        <span class="export__label">时间段（{{ TIME_ZONE_NOTE }}）</span>
        <StellaDatePicker
          v-model="range"
          type="daterange"
          aria-label="导出时间段"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
        />
        <span class="export__hint">不选时间段就导出全部。按天计算，包含开始和结束两天。</span>
      </div>

      <StellaInlineError v-if="error" :error="error" :retry="download" />

      <div class="export__actions">
        <StellaButton variant="primary" :loading="downloading" @click="download">下载</StellaButton>
        <span class="export__hint">文件是 JSON，只包含脱敏后的日志字段，不含聊天正文与密钥。</span>
      </div>
    </div>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import {
  StellaButton,
  StellaDatePicker,
  StellaGlassCard,
  StellaInlineError,
  StellaSegmented,
  feedback,
  type StellaOptionValue
} from '@/components/ui'
import { diagnosticsService, type ExportSource } from '@/api/diagnostics'
import { requestFailure, type RequestFailure } from '@/api/response'
import { saveBlob } from '@/utils/blob'
import { projectDayBounds } from '@/utils/time'

const SOURCE_OPTIONS = [
  { label: '运行日志', value: 'runtime' },
  { label: '操作日志', value: 'audit' },
  { label: '两者', value: 'all' }
]
const TIME_ZONE_NOTE = '北京时间'

const source = ref<StellaOptionValue>('all')
const range = ref<string | [string, string] | null | undefined>(null)
const downloading = ref(false)
const error = ref<RequestFailure | null>(null)

async function download() {
  downloading.value = true
  error.value = null
  const [fromDay, toDay] = Array.isArray(range.value) ? range.value : [null, null]
  const exportSource = source.value as ExportSource
  try {
    const file = await diagnosticsService.exportLogs({
      source: exportSource,
      from: fromDay ? projectDayBounds(fromDay).start : null,
      to: toDay ? projectDayBounds(toDay).end : null
    })
    const filename = file.filename ?? `stella-logs-${exportSource}.json`
    saveBlob(file.blob, filename)
    feedback.success(`已导出 ${filename}`)
  } catch (cause) {
    error.value = requestFailure(cause)
  } finally {
    downloading.value = false
  }
}
</script>

<style scoped>
.export {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 640px;
}

.export__field {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-xs);
}

.export__label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.export__hint {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.export__actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}
</style>
