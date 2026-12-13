<template>
  <StellaDrawer :visible="sticker !== null" title="编辑表情" size="480px" @update:visible="value => !value && requestClose()">
    <div v-if="sticker" class="sticker-edit">
      <div class="sticker-edit__preview">
        <StickerThumb :role-id="roleId" :slug="sticker.slug" :animated="sticker.animated" :alt="form.name" />
        <div class="sticker-edit__facts">
          <StellaBadge v-if="modeTone" :status="modeTone" :text="sendModeText(sticker)" />
          <StellaBadge v-else :text="sendModeText(sticker)" />
          <span>{{ formatLabel }} · {{ sticker.width }}×{{ sticker.height }} · {{ sizeText }}</span>
          <span>{{ sentText }}</span>
        </div>
      </div>

      <StellaAlert
        v-if="sticker.blocked_by_policy"
        type="warning"
        title="这张不会发出去"
        description="标签里有发送前的拦截词（例如「暴力」「血腥」）。去掉那个标签后才会发。"
      />
      <StellaAlert v-if="failure" type="error" :title="failure.message" :description="failure.hint" />

      <label class="sticker-edit__field">
        <span>名称</span>
        <StellaInput v-model="form.name" :maxlength="STICKER_LIMITS.name" show-count :disabled="busy" :error="nameError" aria-label="名称" />
      </label>
      <label class="sticker-edit__field">
        <span>描述（伴侣挑表情时会读）</span>
        <StellaTextarea v-model="form.description" :maxlength="STICKER_LIMITS.description" show-count :rows="2" :disabled="busy" aria-label="描述" />
      </label>
      <label class="sticker-edit__field">
        <span>情绪（最多 {{ STICKER_LIMITS.labels }} 个）</span>
        <StellaSelect v-model="form.emotions" :options="EMOTION_OPTIONS" multiple :disabled="busy" placeholder="还没选" :error="form.emotions.length > STICKER_LIMITS.labels ? `最多 ${STICKER_LIMITS.labels} 个` : false" aria-label="情绪" />
      </label>
      <label class="sticker-edit__field">
        <span>场景（最多 {{ STICKER_LIMITS.labels }} 个）</span>
        <StellaSelect v-model="form.scenes" :options="SCENE_OPTIONS" multiple :disabled="busy" placeholder="还没选" :error="form.scenes.length > STICKER_LIMITS.labels ? `最多 ${STICKER_LIMITS.labels} 个` : false" aria-label="场景" />
      </label>
      <p v-if="!form.emotions.length && !form.scenes.length" class="sticker-edit__hint">情绪和场景都空着的表情不会自动发出（待打标签）。</p>
      <label class="sticker-edit__field">
        <span>自由标签（用逗号或顿号隔开，最多 {{ STICKER_LIMITS.tags }} 个）</span>
        <StellaInput v-model="form.tags" :disabled="busy" :error="tagsError ?? false" placeholder="例如：挥手、猫" aria-label="自由标签" />
      </label>
      <p class="sticker-edit__hint">标签里写了「暴力」「血腥」这类词，这张就不会发出去，这是发送前的拦截规则。</p>

      <StellaSwitch v-model="form.enabled" label="启用（伴侣可以发这张）" :disabled="busy" />
      <template v-if="!sticker.animated">
        <StellaSwitch v-model="form.allowImageSend" label="允许以图片发出" :disabled="busy" />
        <p class="sticker-edit__hint">静态图在微信里不能当表情发，开着时会作为一张图片发出去。</p>
      </template>

      <div class="sticker-edit__retag">
        <StellaTooltip :content="retagBlocked ?? ''" :disabled="!retagBlocked">
          <span>
            <StellaButton variant="assist" size="sm" :loading="retagging" :disabled="busy || Boolean(retagBlocked)" @click="retag">AI 重新打标签</StellaButton>
          </span>
        </StellaTooltip>
        <span v-if="suggested" class="sticker-edit__hint">已填入 AI 的建议，点「保存」才生效。</span>
      </div>
    </div>

    <template #footer>
      <StellaButton variant="danger" :disabled="busy" @click="remove">删除</StellaButton>
      <span class="sticker-edit__spacer" />
      <StellaButton :disabled="busy" @click="requestClose">取消</StellaButton>
      <StellaButton variant="primary" :loading="saving" :disabled="busy || !canSave" @click="save">保存</StellaButton>
    </template>
  </StellaDrawer>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  feedback,
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaDrawer,
  StellaInput,
  StellaSelect,
  StellaSwitch,
  StellaTextarea,
  StellaTooltip
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import {
  EMOTION_LABELS,
  normalizeTags,
  SCENE_LABELS,
  sendModeText,
  STICKER_EMOTIONS,
  STICKER_LIMITS,
  STICKER_SCENES,
  stickersService,
  tagsProblem,
  type Sticker,
  type StickerEmotion,
  type StickerPatch,
  type StickerScene,
  type TaggingCapability
} from '@/api/stickers'
import { formatProjectDateTime } from '@/utils/time'
import StickerThumb from './StickerThumb.vue'

/**
 * 编辑一张表情（N11 §3 PATCH / DELETE / retag）：名称、描述、情绪、场景、自由标签、启用、「允许以图片发出」（只有静态图）。
 * 「AI 重新打标签」只把建议填进表单，用户点保存才写入；删除不可撤销，先确认。
 */
const props = defineProps<{ roleId: string; sticker: Sticker | null; tagging: TaggingCapability | null }>()
const emit = defineEmits<{ close: []; saved: [sticker: Sticker]; removed: [slug: string] }>()

const EMOTION_OPTIONS = STICKER_EMOTIONS.map(value => ({ value, label: EMOTION_LABELS[value] }))
const SCENE_OPTIONS = STICKER_SCENES.map(value => ({ value, label: SCENE_LABELS[value] }))
const FORMAT_LABELS: Record<string, string> = { gif: 'GIF', png: 'PNG', jpeg: 'JPEG', webp: 'WebP' }

const form = reactive({ name: '', description: '', emotions: [] as StickerEmotion[], scenes: [] as StickerScene[], tags: '', enabled: true, allowImageSend: true })
const original = ref('')
const saving = ref(false)
const retagging = ref(false)
const suggested = ref(false)
const failure = ref<RequestFailure | null>(null)

const busy = computed(() => saving.value || retagging.value)
const snapshot = () => JSON.stringify(form)
const dirty = computed(() => props.sticker !== null && snapshot() !== original.value)
const tags = computed(() => normalizeTags(form.tags))
const tagsError = computed(() => tagsProblem(tags.value))
const nameError = computed(() => (form.name.trim() ? false : '写个名称'))
const canSave = computed(() => dirty.value && !tagsError.value && Boolean(form.name.trim())
  && form.emotions.length <= STICKER_LIMITS.labels && form.scenes.length <= STICKER_LIMITS.labels)

const formatLabel = computed(() => {
  const value = props.sticker
  if (!value) return ''
  return `${FORMAT_LABELS[value.format] ?? value.format}${value.animated ? ` 动图 · ${value.frames} 帧` : ' 静态图'}`
})
const sizeText = computed(() => {
  const bytes = props.sticker?.bytes ?? 0
  if (bytes < 1024) return `${bytes} B`
  return bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(0)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`
})
const sentText = computed(() => {
  const value = props.sticker
  if (!value?.sent_count || !value.last_sent_at) return '还没发过'
  return `发过 ${value.sent_count} 次，最近一次 ${formatProjectDateTime(new Date(value.last_sent_at), { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })}`
})
const modeTone = computed<'success' | 'warning' | 'info' | null>(() => {
  const value = props.sticker
  if (!value || !value.enabled) return null
  if (value.send_mode === 'sticker' || value.send_mode === 'image') return 'success'
  if (value.send_mode === 'untagged' || value.send_mode === 'collect_only') return 'warning'
  return null
})
const retagBlocked = computed(() => {
  const capability = props.tagging
  if (!capability?.provider_id) return '没有使用中的供应商，先到供应商中心设一个'
  if (capability.image_input === 'unsupported') return `「${capability.provider_name ?? capability.provider_id}」不能看图，只能手动打标签`
  return null
})

function fill(value: Sticker) {
  Object.assign(form, {
    name: value.name, description: value.description, emotions: [...value.emotions], scenes: [...value.scenes],
    tags: value.tags.join('、'), enabled: value.enabled, allowImageSend: value.allow_image_send ?? true
  })
  original.value = snapshot()
  suggested.value = false
  failure.value = null
}

watch(() => props.sticker?.slug, () => {
  if (props.sticker) fill(props.sticker)
}, { immediate: true })

async function requestClose() {
  if (busy.value) return
  if (dirty.value) {
    const ok = await feedback.confirm({ title: '放弃修改？', message: '这张表情的修改还没保存。', confirmText: '放弃修改', cancelText: '继续编辑' })
    if (!ok) return
  }
  emit('close')
}

async function save() {
  const value = props.sticker
  if (!value || !canSave.value) return
  const patch: StickerPatch = {
    name: form.name.trim(), description: form.description.trim(), emotions: form.emotions, scenes: form.scenes,
    tags: tags.value, enabled: form.enabled,
    ...(value.animated ? {} : { allow_image_send: form.allowImageSend })
  }
  saving.value = true
  failure.value = null
  try {
    const saved = await stickersService.update(props.roleId, value.slug, patch)
    emit('saved', saved)
    feedback.success('已保存')
  } catch (error) {
    failure.value = requestFailure(error)
  } finally {
    saving.value = false
  }
}

async function retag() {
  const value = props.sticker
  if (!value) return
  retagging.value = true
  failure.value = null
  try {
    const suggestion = await stickersService.retag(props.roleId, value.slug)
    Object.assign(form, {
      name: suggestion.name || form.name,
      description: suggestion.description,
      emotions: suggestion.emotions.slice(0, STICKER_LIMITS.labels),
      scenes: suggestion.scenes.slice(0, STICKER_LIMITS.labels),
      tags: suggestion.tags.join('、')
    })
    suggested.value = true
  } catch (error) {
    failure.value = requestFailure(error)
  } finally {
    retagging.value = false
  }
}

async function remove() {
  const value = props.sticker
  if (!value) return
  const ok = await feedback.confirm({
    title: `删除「${value.name}」？`,
    message: '图片文件和标签会一起删掉，不能撤销。以后再导入同一张图，发送统计会接着算。',
    confirmText: '删除',
    danger: true
  })
  if (!ok) return
  saving.value = true
  try {
    await stickersService.remove(props.roleId, value.slug)
    emit('removed', value.slug)
    feedback.success('已删除')
  } catch (error) {
    failure.value = requestFailure(error)
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.sticker-edit {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.sticker-edit__preview {
  display: grid;
  grid-template-columns: 120px 1fr;
  gap: var(--spacing-md);
  align-items: center;
}

.sticker-edit__facts {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.sticker-edit__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  color: var(--color-text-secondary);
}

.sticker-edit__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.sticker-edit__retag {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.sticker-edit__spacer {
  flex: 1;
}
</style>
