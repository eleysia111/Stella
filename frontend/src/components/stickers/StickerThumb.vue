<template>
  <div
    class="sticker-thumb"
    :class="{ 'is-loading': !url && !failed, 'is-failed': failed }"
    @mouseenter="hovering = true"
    @mouseleave="hovering = false"
  >
    <StellaSpinner v-if="!url && !failed" size="sm" />
    <span v-else-if="failed" class="sticker-thumb__failed">预览读不出来</span>
    <template v-else>
      <!-- 动图默认显示首帧，悬停时才播放（G17）；静态图直接显示 -->
      <img v-show="!animated || hovering || !still" :src="url" :alt="alt" class="sticker-thumb__img" @load="captureStill" @error="failed = true" />
      <canvas v-if="animated" v-show="still && !hovering" ref="canvasEl" class="sticker-thumb__img" aria-hidden="true" />
    </template>
  </div>
</template>

<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { StellaSpinner } from '@/components/ui'
import { stickersService } from '@/api/stickers'
import { createObjectUrlHolder } from '@/utils/blob'

/**
 * 表情预览：文件接口要带鉴权头，取成 object URL 再显示；卸载或换图时释放。
 * 动图把加载完成那一刻的画面（首帧）画到 canvas 上当静止图，鼠标移上来换成 <img> 播放。
 */
const props = defineProps<{ roleId: string; slug: string; animated: boolean; alt: string }>()

const url = ref('')
const failed = ref(false)
const hovering = ref(false)
const still = ref(false)
const canvasEl = ref<HTMLCanvasElement | null>(null)
const holder = createObjectUrlHolder()
let controller: AbortController | null = null

async function load() {
  controller?.abort()
  controller = new AbortController()
  failed.value = false
  still.value = false
  url.value = ''
  try {
    const blob = await stickersService.file(props.roleId, props.slug, controller.signal)
    url.value = holder.set(blob) ?? ''
  } catch (error) {
    if ((error as Error)?.name === 'AbortError') return
    // 预览失败只影响这一张卡片，卡片上写明，不打断表情墙
    failed.value = true
  }
}

async function captureStill(event: Event) {
  if (!props.animated || still.value) return
  await nextTick()
  const image = event.target as HTMLImageElement
  const canvas = canvasEl.value
  const context = canvas?.getContext('2d')
  if (!canvas || !context || !image.naturalWidth) return
  canvas.width = image.naturalWidth
  canvas.height = image.naturalHeight
  context.drawImage(image, 0, 0)
  still.value = true
}

watch(() => [props.roleId, props.slug], load, { immediate: true })

onBeforeUnmount(() => {
  controller?.abort()
  holder.dispose()
})
</script>

<style scoped>
.sticker-thumb {
  display: flex;
  align-items: center;
  justify-content: center;
  aspect-ratio: 1;
  overflow: hidden;
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
}

.sticker-thumb__img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
}

.sticker-thumb__failed {
  padding: var(--spacing-sm);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  text-align: center;
}
</style>
