<template>
  <StellaGlassCard :title="title" padding="md" class="asset-slot">
    <div class="asset-slot__body">
      <div class="asset-slot__preview" :class="`is-${type}`">
        <img v-if="url" :src="url" :alt="`${roleName}的${label}`" class="asset-slot__image" />
        <span v-else class="asset-slot__empty">{{ required ? `还没有${label}（必填）` : `还没有${label}` }}</span>
      </div>

      <div class="asset-slot__side">
        <StellaUpload
          v-model="picked"
          accept=".png,.jpg,.jpeg,.webp"
          :max-size="SOURCE_MAX_BYTES"
          :placeholder="url ? `选择新图片更换${label}` : `选择图片作为${label}`"
          :disabled="busy"
        />
        <p class="asset-slot__hint">选好后可以裁剪成 {{ aspect }}。裁剪结果不超过 {{ limitText }}。</p>
        <StellaInlineError v-if="error" :error="error" />
        <div v-if="hasAsset" class="asset-slot__actions">
          <StellaPopconfirm :title="`删除上传的${label}，恢复为角色包自带的？`" confirm-text="删除" danger @confirm="remove">
            <StellaButton size="sm" variant="text" :loading="busy">删除</StellaButton>
          </StellaPopconfirm>
        </div>
      </div>
    </div>

    <StellaImageCropper
      v-model:visible="cropping"
      :src="sourceUrl"
      :aspect="aspect"
      :max-bytes="ASSET_MAX_BYTES[type]"
      :title="`裁剪${label}`"
      @confirm="upload"
    />
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  StellaButton,
  StellaGlassCard,
  StellaImageCropper,
  StellaInlineError,
  StellaPopconfirm,
  StellaUpload,
  feedback
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { ASSET_MAX_BYTES, roleStudioService, type AssetType } from '@/api/roleStudio'
import { useRolesStore } from '@/stores/roles'

/**
 * 一个素材上传位（规划 §5.4「形象」）：选图 → StellaImageCropper 裁剪 → 上传；可删除恢复为默认。
 * 大小与格式的最终校验在后端（契约 R12），这里只在选原图时拦一次明显过大的文件。
 */
const props = withDefaults(
  defineProps<{ roleId: string; roleName: string; type: AssetType; label: string; required?: boolean }>(),
  { required: false }
)

const emit = defineEmits<{ changed: [] }>()

/** 原图上限：裁剪会重新编码并缩到规定边长，原图可以比后端上限大 */
const SOURCE_MAX_BYTES = 20 * 1024 * 1024

const rolesStore = useRolesStore()

const picked = ref<File | null>(null)
const sourceUrl = ref('')
const cropping = ref(false)
const busy = ref(false)
const error = ref<RequestFailure | null>(null)

const aspect = computed(() => (props.type === 'avatar' ? '1:1' : '3:4'))
const title = computed(() => `${props.label}（${aspect.value}）`)
const limitText = computed(() => `${ASSET_MAX_BYTES[props.type] / 1024 / 1024} MB`)
const url = computed(() => rolesStore.assetUrl(props.roleId, props.type))
const hasAsset = computed(() => Boolean(rolesStore.byId.get(props.roleId)?.assets?.[props.type]))

function releaseSource() {
  if (sourceUrl.value) URL.revokeObjectURL(sourceUrl.value)
  sourceUrl.value = ''
}

watch(picked, file => {
  if (!file) return
  releaseSource()
  sourceUrl.value = URL.createObjectURL(file)
  error.value = null
  cropping.value = true
})

watch(cropping, open => {
  // 关掉裁剪框（确认或取消）后清掉选中的文件，同一张图可以再选一次
  if (!open) picked.value = null
})

/** 素材变了：丢掉缓存的 object URL，重读注册表拿新的 assets 引用 */
async function refresh() {
  rolesStore.forgetAssets(props.roleId)
  await rolesStore.load()
  emit('changed')
}

async function upload(blob: Blob) {
  cropping.value = false
  busy.value = true
  error.value = null
  try {
    await roleStudioService.uploadAsset(props.roleId, props.type, blob)
    await refresh()
    feedback.success(`${props.label}已更新`)
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    busy.value = false
  }
}

async function remove() {
  busy.value = true
  error.value = null
  try {
    const result = await roleStudioService.deleteAsset(props.roleId, props.type)
    await refresh()
    feedback.success(result.default_available ? `已恢复角色包自带的${props.label}` : `已删除${props.label}`)
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    busy.value = false
  }
}

onBeforeUnmount(releaseSource)
</script>

<style scoped>
.asset-slot__body {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: var(--spacing-lg);
  align-items: start;
}

.asset-slot__preview {
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-bg-primary);
}

.asset-slot__preview.is-avatar {
  width: 160px;
  aspect-ratio: 1 / 1;
}

.asset-slot__preview.is-illustration {
  width: 160px;
  aspect-ratio: 3 / 4;
}

.asset-slot__image {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.asset-slot__empty {
  padding: var(--spacing-md);
  font-size: var(--font-size-small);
  text-align: center;
  color: var(--color-text-tertiary);
}

.asset-slot__side {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  min-width: 0;
}

.asset-slot__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.asset-slot__actions {
  display: flex;
  justify-content: flex-end;
}
</style>
