<template>
  <StellaModal
    :visible="visible"
    :title="title"
    width="640px"
    :loading="loading"
    @update:visible="emit('update:visible', $event)"
    @closed="destroy"
  >
    <StellaInlineError v-if="loadError" :error="loadError" />
    <div v-else class="stella-image-cropper">
      <div class="stella-image-cropper__stage">
        <img ref="imageEl" :src="src" alt="待裁剪的图片" class="stella-image-cropper__image" crossorigin="anonymous" />
      </div>
      <p class="stella-image-cropper__hint">
        拖动选框调整范围，滚轮缩放。导出为 WebP，长边不超过 {{ outputLongEdge }}px。
      </p>
      <StellaAlert v-if="sizeWarning" type="warning" :title="sizeWarning" />
    </div>
    <template #footer>
      <StellaButton variant="ghost" @click="emit('update:visible', false)">取消</StellaButton>
      <StellaButton variant="primary" :loading="exporting" :disabled="!ready || !!loadError" @click="confirm">
        确认裁剪
      </StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import type Cropper from 'cropperjs'
import StellaAlert from './StellaAlert.vue'
import StellaButton from './StellaButton.vue'
import StellaInlineError from './StellaInlineError.vue'
import StellaModal from './StellaModal.vue'

/**
 * 头像 / 立绘裁剪。cropperjs 1.7.0（经典 API，单包无子依赖）按需异步加载，不进首屏包。
 * 只负责在浏览器里裁剪并导出 Blob，上传与大小校验仍以后端为准。
 * 导出超过 maxBytes 时提示并降低质量重试一次；仍超限则不 emit，由用户换图。
 */
const props = withDefaults(
  defineProps<{
    visible: boolean
    src: string
    aspect?: '1:1' | '3:4'
    /** 导出长边像素；默认头像 512、立绘 1536 */
    maxOutput?: number
    /** 后端大小上限（字节）；不传则不校验 */
    maxBytes?: number
    title?: string
  }>(),
  { aspect: '1:1', maxOutput: undefined, maxBytes: undefined, title: '裁剪图片' }
)

const emit = defineEmits<{ 'update:visible': [value: boolean]; confirm: [blob: Blob] }>()

const ASPECT = { '1:1': 1, '3:4': 3 / 4 }
const QUALITY = [0.92, 0.75] as const

const imageEl = ref<HTMLImageElement>()
const cropper = shallowRef<Cropper>()
const loading = ref(false)
const ready = ref(false)
const exporting = ref(false)
const loadError = ref<Error>()
const sizeWarning = ref('')

const outputLongEdge = computed(() => props.maxOutput ?? (props.aspect === '1:1' ? 512 : 1536))

watch(
  () => [props.visible, props.src] as const,
  async ([visible]) => {
    if (!visible) return
    destroy()
    await nextTick()
    await create()
  },
  { immediate: true }
)

async function create() {
  if (!imageEl.value) return
  loading.value = true
  loadError.value = undefined
  sizeWarning.value = ''
  try {
    const [{ default: CropperClass }] = await Promise.all([
      import('cropperjs'),
      import('cropperjs/dist/cropper.css')
    ])
    cropper.value = new CropperClass(imageEl.value, {
      aspectRatio: ASPECT[props.aspect],
      viewMode: 1,
      autoCropArea: 0.9,
      background: false,
      ready: () => {
        ready.value = true
        loading.value = false
      }
    })
  } catch (error) {
    loading.value = false
    loadError.value = new Error(`裁剪组件加载失败：${error instanceof Error ? error.message : String(error)}`)
  }
}

function destroy() {
  cropper.value?.destroy()
  cropper.value = undefined
  ready.value = false
}

function toBlob(canvas: HTMLCanvasElement, quality: number) {
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob(
      blob => (blob ? resolve(blob) : reject(new Error('浏览器未能导出 WebP 图片'))),
      'image/webp',
      quality
    )
  })
}

async function confirm() {
  if (!cropper.value) return
  exporting.value = true
  sizeWarning.value = ''
  try {
    const edge = outputLongEdge.value
    const ratio = ASPECT[props.aspect]
    // ratio ≤ 1：高为长边
    const canvas = cropper.value.getCroppedCanvas({
      width: Math.round(ratio >= 1 ? edge : edge * ratio),
      height: Math.round(ratio >= 1 ? edge / ratio : edge),
      imageSmoothingQuality: 'high'
    })
    let blob = await toBlob(canvas, QUALITY[0])
    if (props.maxBytes && blob.size > props.maxBytes) {
      sizeWarning.value = `图片 ${formatKb(blob.size)} 超过上限 ${formatKb(props.maxBytes)}，已降低质量重试`
      blob = await toBlob(canvas, QUALITY[1])
      if (blob.size > props.maxBytes) {
        sizeWarning.value = `降低质量后仍有 ${formatKb(blob.size)}，超过上限 ${formatKb(props.maxBytes)}，请缩小选框或换一张图`
        return
      }
    }
    emit('confirm', blob)
    emit('update:visible', false)
  } catch (error) {
    loadError.value = error instanceof Error ? error : new Error(String(error))
  } finally {
    exporting.value = false
  }
}

function formatKb(bytes: number) {
  return `${Math.round(bytes / 1024)} KB`
}

onBeforeUnmount(destroy)
</script>

<style scoped>
.stella-image-cropper {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.stella-image-cropper__stage {
  height: 360px;
  border-radius: var(--radius-md);
  overflow: hidden;
  background: var(--color-bg-primary);
}

.stella-image-cropper__image {
  display: block;
  max-width: 100%;
}

.stella-image-cropper__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

/* cropperjs 默认蓝色控制柄与选框改为青色（线条角色），遮罩用 Stella 遮罩色 */
.stella-image-cropper :deep(.cropper-view-box) {
  outline: var(--focus-ring);
  outline-color: var(--color-primary-cyan);
}

.stella-image-cropper :deep(.cropper-line),
.stella-image-cropper :deep(.cropper-point) {
  background-color: var(--color-primary-cyan);
}

.stella-image-cropper :deep(.cropper-modal) {
  background-color: var(--color-bg-primary);
  opacity: 0.75;
}

.stella-image-cropper :deep(.cropper-dashed) {
  border-color: var(--color-text-tertiary);
}
</style>
