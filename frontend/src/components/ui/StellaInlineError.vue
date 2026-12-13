<template>
  <div class="stella-inline-error" role="alert">
    <div class="stella-inline-error__main">
      <ElIcon class="stella-inline-error__icon" aria-hidden="true"><CircleClose /></ElIcon>
      <p class="stella-inline-error__message">{{ failure.message }}</p>
      <StellaButton v-if="retry" size="sm" @click="retry()">重试</StellaButton>
    </div>
    <details class="stella-inline-error__details">
      <summary>详情</summary>
      <dl class="stella-inline-error__meta">
        <template v-if="statusLabel">
          <dt>status</dt>
          <dd>{{ statusLabel }}</dd>
        </template>
        <dt>code</dt>
        <dd>{{ failure.code }}</dd>
        <template v-if="failure.requestId">
          <dt>request_id</dt>
          <dd>{{ failure.requestId }}</dd>
        </template>
      </dl>
      <StellaButton size="sm" variant="ghost" @click="copy">复制详情</StellaButton>
    </details>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { ElIcon } from 'element-plus'
import { CircleClose } from '@element-plus/icons-vue'
import { failureStatusLabel, requestFailure, type RequestFailure } from '@/api/response'
import StellaButton from './StellaButton.vue'
import { feedback } from './feedback'

/**
 * 主文案只放友好说明；status / code / request_id 放「详情」折叠区，可复制。
 * 禁止把 request_id 拼进主文案，也禁止隐藏它（路线图诊断裁决）。
 * error 可传已归一化的 RequestFailure，也可直接传原始异常，由 requestFailure 归一化。
 */
const props = defineProps<{ error: RequestFailure | unknown; retry?: () => void }>()

const failure = computed<RequestFailure>(() => {
  const value = props.error as Partial<RequestFailure> | null
  if (value && typeof value.code === 'string' && typeof value.message === 'string' && 'status' in value) {
    return value as RequestFailure
  }
  return requestFailure(props.error)
})

/** 后台任务失败这类没有 HTTP 状态码的业务错误不写 status（不是网络问题） */
const statusLabel = computed(() => failureStatusLabel(failure.value))

async function copy() {
  const { code, requestId } = failure.value
  const text = `${statusLabel.value ? `status=${statusLabel.value} ` : ''}code=${code}${requestId ? ` request_id=${requestId}` : ''}`
  try {
    await navigator.clipboard.writeText(text)
    feedback.success('已复制错误详情')
  } catch (error) {
    feedback.error(`复制失败：${error instanceof Error ? error.message : String(error)}`)
  }
}
</script>

<style scoped>
.stella-inline-error {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding: var(--spacing-md) var(--spacing-lg);
  border: 1px solid var(--color-error);
  border-radius: var(--radius-md);
  background: color-mix(in srgb, var(--color-error) 8%, transparent);
}

.stella-inline-error__main {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.stella-inline-error__icon {
  color: var(--color-error);
  flex-shrink: 0;
}

.stella-inline-error__message {
  flex: 1;
  margin: 0;
  color: var(--color-text-primary);
  line-height: var(--line-height-normal);
}

.stella-inline-error__details {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.stella-inline-error__details summary {
  cursor: pointer;
  width: fit-content;
}

.stella-inline-error__details summary:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-inline-error__meta {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: var(--spacing-xs) var(--spacing-md);
  margin: var(--spacing-sm) 0;
  font-family: var(--font-family-mono);
}

.stella-inline-error__meta dd {
  margin: 0;
  color: var(--color-text-secondary);
  word-break: break-all;
}
</style>
