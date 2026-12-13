<template>
  <div class="video-test">
    <StellaSkeleton v-if="loading && !test" :rows="2" />
    <StellaInlineError v-else-if="loadError && !test" :error="loadError" :retry="load" />
    <template v-else>
      <div class="video-test__head">
        <StellaBadge v-if="summary.status" :status="summary.status" :text="summary.title" />
        <StellaBadge v-else tone="neutral" :text="summary.title" />
        <StellaButton :loading="running" :disabled="loading" @click="run">{{ running ? '测试中，最长 1 分钟' : '测一次' }}</StellaButton>
      </div>
      <p class="video-test__detail">{{ summary.detail }}</p>
      <StellaKeyValue v-if="test && test.status !== 'untested'" :items="facts" :columns="2" />
      <p v-if="tooSoon" class="video-test__detail" role="status">{{ tooSoon }}</p>
      <StellaInlineError v-if="runError" :error="runError" />
      <p class="video-test__note">
        测试用当前使用中的对话供应商，发一段本机生成的 3 秒视频（三种颜色依次出现），问它颜色的先后顺序。
        花费很少（视频部分约 200 个输入 token）；换了供应商或模型后要重新测。
      </p>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { StellaBadge, StellaButton, StellaInlineError, StellaKeyValue, StellaSkeleton, feedback } from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { surfingService, type VideoInputTest } from '@/api/surfing'
import { formatProjectDateTime } from '@/utils/time'
import { videoTestSummary, videoTestTooSoonText } from '@/utils/surfingPresentation'

/**
 * D28 §4.2「视频输入测试」：整台电脑一份，测的是当前使用中的对话供应商和模型。
 * 测完通知父页重读设置（`native_video_ready` 跟着变）；结果也通过 `result` 交给父页，决定原生视频开关能不能打开。
 */
const emit = defineEmits<{ result: [value: VideoInputTest | null]; tested: [] }>()

const test = ref<VideoInputTest | null>(null)
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const running = ref(false)
const runError = ref<RequestFailure | null>(null)
const tooSoon = ref('')
let controller: AbortController | null = null

const summary = computed(() => videoTestSummary(test.value))

const facts = computed(() => {
  const value = test.value
  if (!value) return []
  const tokens = value.usage && (value.usage.prompt_tokens !== null || value.usage.completion_tokens !== null)
    ? `输入 ${value.usage.prompt_tokens ?? '—'} / 输出 ${value.usage.completion_tokens ?? '—'}`
    : null
  const testedAt = value.tested_at ? new Date(value.tested_at) : null
  return [
    { label: '供应商', value: value.provider_id ?? null },
    { label: '模型', value: value.model ?? null, mono: true },
    { label: '测试时间', value: testedAt && !Number.isNaN(testedAt.getTime()) ? formatProjectDateTime(testedAt, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false }) : null },
    { label: '用时', value: typeof value.elapsed_ms === 'number' ? `${(value.elapsed_ms / 1000).toFixed(1)} 秒` : null },
    { label: 'token', value: tokens }
  ]
})

async function load() {
  controller?.abort()
  const current = (controller = new AbortController())
  loading.value = true
  try {
    test.value = await surfingService.videoInputTest(current.signal)
    loadError.value = null
    emit('result', test.value)
  } catch (caught) {
    if (isCanceled(caught)) return
    loadError.value = requestFailure(caught)
  } finally {
    if (controller === current) loading.value = false
  }
}

async function run() {
  running.value = true
  runError.value = null
  tooSoon.value = ''
  try {
    test.value = await surfingService.runVideoInputTest()
    emit('result', test.value)
    emit('tested')
    const outcome = videoTestSummary(test.value)
    if (outcome.ready) feedback.success('测试通过，可以打开原生视频')
    else feedback.warning(`测试结果：${outcome.title}`)
  } catch (caught) {
    const failure = requestFailure(caught)
    if (failure.code === 'VIDEO_INPUT_TEST_TOO_SOON') tooSoon.value = videoTestTooSoonText(failure.details?.retry_at)
    else runError.value = failure
  } finally {
    running.value = false
  }
}

onMounted(load)
onBeforeUnmount(() => controller?.abort())

defineExpose({ reload: load })
</script>

<style scoped>
.video-test {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.video-test__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.video-test__detail {
  margin: 0;
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.video-test__note {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}
</style>
