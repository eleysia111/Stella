<template>
  <section class="style-refs" aria-label="形象参考图">
    <div class="style-refs__head">
      <h3 class="style-refs__title">上传形象参考图（可选）</h3>
      <StellaBadge v-if="style?.references.length" status="warning" text="待确认" />
    </div>
    <p class="style-refs__hint">
      以后想让{{ roleName }}画表情包，需要一张 Q 版图或画风样图当参考。这里只上传，不画也不补全；
      完成新建后到角色工坊「表情包 → 画表情包」确认形象卡，确认后才能画。
    </p>

    <StellaSkeleton v-if="!style && !loadError" :rows="2" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="load" />
    <div v-else-if="style" class="style-refs__slots">
      <div v-for="ref in style.references" :key="ref.file" class="style-refs__slot">
        <AuthImage :source="`${roleId}/${ref.file}`" :load="signal => stickerDrawingService.referenceImage(roleId, ref.file, signal)" :alt="`参考图 ${ref.file}`" />
        <span class="style-refs__remove">
          <StellaIconButton :icon="Close" :label="`移除参考图 ${ref.file}`" variant="secondary" size="sm" :disabled="uploading" @click="remove(ref.file)" />
        </span>
      </div>
      <div v-if="style.references.length < STYLE_LIMITS.references" class="style-refs__slot is-empty">
        <StellaUpload
          :model-value="null"
          :accept="STYLE_LIMITS.referenceAccept"
          :max-size="STYLE_LIMITS.referenceBytes"
          :loading="uploading"
          loading-text="正在上传……"
          :error="uploadError"
          placeholder="拖入或选择"
          @update:model-value="upload"
        />
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { Close } from '@element-plus/icons-vue'
import { StellaBadge, StellaIconButton, StellaInlineError, StellaSkeleton, StellaUpload } from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { STYLE_LIMITS, stickerDrawingService, type StickerStyle } from '@/api/stickerDrawing'
import AuthImage from './AuthImage.vue'

/**
 * 新建向导 / 生成链「表情包」那一步的形象参考图（G19e，N12 §3「新建向导」，§2.2 第 12 条）：
 * 只上传、移除，不调用 AI 补全也不画；形象卡停在 draft，之后到角色工坊确认。
 */
const props = defineProps<{ roleId: string; roleName: string }>()

const style = ref<StickerStyle | null>(null)
const loadError = ref<RequestFailure | null>(null)
const uploading = ref(false)
const uploadError = ref('')

async function load() {
  try {
    style.value = await stickerDrawingService.getStyle(props.roleId)
    loadError.value = null
  } catch (error) {
    loadError.value = requestFailure(error)
  }
}

async function upload(file: File | null) {
  if (!file) return
  uploading.value = true
  uploadError.value = ''
  try {
    style.value = await stickerDrawingService.uploadReference(props.roleId, file)
  } catch (error) {
    const failure = requestFailure(error)
    uploadError.value = [failure.message, failure.hint].filter(Boolean).join(' ')
  } finally {
    uploading.value = false
  }
}

async function remove(file: string) {
  uploadError.value = ''
  try {
    style.value = await stickerDrawingService.deleteReference(props.roleId, file)
  } catch (error) {
    const failure = requestFailure(error)
    uploadError.value = [failure.message, failure.hint].filter(Boolean).join(' ')
  }
}

watch(() => props.roleId, load, { immediate: true })
</script>

<style scoped>
.style-refs {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding-bottom: var(--spacing-lg);
  border-bottom: 1px solid var(--color-border-light);
}

.style-refs__head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.style-refs__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.style-refs__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.style-refs__slots {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(128px, 160px));
  gap: var(--spacing-sm);
}

.style-refs__slot {
  position: relative;
  aspect-ratio: 1;
}

.style-refs__slot.is-empty :deep(.stella-upload),
.style-refs__slot.is-empty :deep(.stella-upload__zone) {
  height: 100%;
}

.style-refs__slot.is-empty :deep(.stella-upload__zone) {
  justify-content: center;
  padding: var(--spacing-sm);
}

.style-refs__remove {
  position: absolute;
  top: var(--spacing-xs);
  right: var(--spacing-xs);
}
</style>
