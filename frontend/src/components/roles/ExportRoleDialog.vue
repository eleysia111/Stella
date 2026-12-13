<template>
  <StellaModal :visible="visible" :title="`导出「${role.name}」`" width="480px" :loading="exporting" @update:visible="close">
    <div class="export-dialog">
      <StellaSpinner v-if="loadingStickers" show-label label="正在读取表情库" />
      <template v-else>
        <p class="export-dialog__note">导出成一个 .sor 角色包，可以在另一台电脑上的 Stella 里导入。记忆、联系人和聊天记录不会放进去。</p>
        <StellaCheckbox
          v-if="stickerCount > 0"
          v-model="includeStickers"
          :label="`包含表情包（${stickerCount} 张，约 ${stickerSize}）`"
          :disabled="exporting"
        />
        <p v-if="exporting" class="export-dialog__note">{{ includeStickers ? '正在打包，表情多时要一两分钟。' : '正在打包。' }}</p>
        <StellaInlineError v-if="error" :error="error" />
      </template>
    </div>

    <template #footer>
      <StellaButton :disabled="exporting" @click="close(false)">取消</StellaButton>
      <StellaButton variant="primary" :loading="exporting" :disabled="loadingStickers" @click="submit">导出</StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { StellaButton, StellaCheckbox, StellaInlineError, StellaModal, StellaSpinner, feedback } from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { rolesService, type RegistryRole } from '@/api/roles'
import { stickersService } from '@/api/stickers'
import { saveBlob } from '@/utils/blob'

/**
 * 导出角色包（D30 §2、§5）。角色有表情时显示「包含表情包」，默认勾上（Q2）；没有表情时不显示。
 * 表情库读不出来时照样能导出，只是不给这个选项。
 */
const props = defineProps<{ visible: boolean; role: Pick<RegistryRole, 'role_id' | 'version' | 'name'> }>()
const emit = defineEmits<{ 'update:visible': [value: boolean] }>()

const loadingStickers = ref(false)
const stickerCount = ref(0)
const stickerBytes = ref(0)
const includeStickers = ref(true)
const exporting = ref(false)
const error = ref<RequestFailure | null>(null)

const stickerSize = computed(() => {
  const megabytes = stickerBytes.value / (1024 * 1024)
  return megabytes >= 1 ? `${Math.round(megabytes)} MB` : `${Math.max(1, Math.round(stickerBytes.value / 1024))} KB`
})

watch(
  () => props.visible,
  async open => {
    if (!open) return
    error.value = null
    includeStickers.value = true
    stickerCount.value = 0
    stickerBytes.value = 0
    loadingStickers.value = true
    try {
      const library = await stickersService.list(props.role.role_id)
      stickerCount.value = library.counts.total
      stickerBytes.value = library.counts.total_bytes ?? 0
    } catch {
      // 表情库读不出来不挡导出：不显示选项，只导出角色本体
      stickerCount.value = 0
    } finally {
      loadingStickers.value = false
    }
  },
  { immediate: true }
)

async function submit() {
  exporting.value = true
  error.value = null
  try {
    const { blob, filename, stickersSkipped } = await rolesService.exportPackage(props.role, {
      includeStickers: includeStickers.value && stickerCount.value > 0
    })
    saveBlob(blob, filename)
    if (stickersSkipped > 0) feedback.warning(`有 ${stickersSkipped} 张表情文件损坏，没有放进包里。`)
    else feedback.success('角色包已导出。')
    emit('update:visible', false)
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    exporting.value = false
  }
}

function close(value: boolean) {
  if (value || exporting.value) return
  emit('update:visible', false)
}
</script>

<style scoped>
.export-dialog {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.export-dialog__note {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
