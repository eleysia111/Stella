<template>
  <div class="auth-image" :class="{ 'is-failed': failed }">
    <StellaSpinner v-if="!url && !failed" size="sm" />
    <span v-else-if="failed" class="auth-image__failed">图片读不出来</span>
    <img v-else :src="url" :alt="alt" class="auth-image__img" @error="failed = true" />
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { StellaSpinner } from '@/components/ui'
import { createObjectUrlHolder } from '@/utils/blob'

/**
 * 需要鉴权头的图片：调用方给一个取 Blob 的函数（参考图、三视图候选、画好的预览），
 * 这里取成 object URL 显示，换图或卸载时释放。source 变了就重新取。
 */
const props = defineProps<{ source: string; load: (signal: AbortSignal) => Promise<Blob>; alt: string }>()
defineExpose({ url: () => url.value })

const url = ref('')
const failed = ref(false)
const holder = createObjectUrlHolder()
let controller: AbortController | null = null

async function fetchImage() {
  controller?.abort()
  controller = new AbortController()
  url.value = ''
  failed.value = false
  try {
    url.value = holder.set(await props.load(controller.signal)) ?? ''
  } catch (error) {
    if ((error as Error)?.name === 'AbortError') return
    // 只影响这一张图：标明读不出来，不打断页面
    failed.value = true
  }
}

watch(() => props.source, fetchImage, { immediate: true })

onBeforeUnmount(() => {
  controller?.abort()
  holder.dispose()
})
</script>

<style scoped>
.auth-image {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  overflow: hidden;
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
}

.auth-image__img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
}

.auth-image__failed {
  padding: var(--spacing-sm);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  text-align: center;
}
</style>
