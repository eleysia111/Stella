<template>
  <StellaGlassCard padding="lg" class="style-card">
    <template #header>
      <div class="style-card__head">
        <h3 class="style-card__title">{{ roleName }}的表情形象卡</h3>
        <StellaBadge v-if="style" :status="statusTone" :text="statusText" />
      </div>
    </template>

    <StellaSkeleton v-if="loading && !style" :rows="4" />
    <StellaInlineError v-else-if="loadError && !style" :error="loadError" :retry="load" />
    <div v-else-if="style" class="style-card__body">
      <section class="style-card__refs" aria-label="参考图">
        <p class="style-card__note">
          上传 1–{{ STYLE_LIMITS.references }} 张参考图：Q 版图、三视图或你喜欢的表情画风样图。不会自动用立绘；想用可以点「从形象里挑一张」。
          形象卡存在{{ roleName }}的角色包里，导出角色时一起带走。
        </p>
        <div class="style-card__slots">
          <div v-for="ref in style.references" :key="ref.file" class="style-card__slot">
            <AuthImage :source="`${roleId}/${ref.file}`" :load="signal => stickerDrawingService.referenceImage(roleId, ref.file, signal)" :alt="`参考图 ${ref.file}`" />
            <StellaBadge class="style-card__slot-tag" :text="ref.source === 'ai_turnaround' ? 'AI 三视图' : '你上传的'" />
            <!-- 图标按钮外层带 Tooltip，定位放在包裹的 span 上 -->
            <span class="style-card__slot-remove">
              <StellaIconButton :icon="Close" :label="`移除参考图 ${ref.file}`" variant="secondary" size="sm" :disabled="busy" @click="removeReference(ref.file)" />
            </span>
          </div>
          <div v-if="style.references.length < STYLE_LIMITS.references" class="style-card__slot is-empty">
            <StellaUpload
              :model-value="null"
              :accept="STYLE_LIMITS.referenceAccept"
              :max-size="STYLE_LIMITS.referenceBytes"
              :loading="uploading"
              loading-text="正在上传……"
              :disabled="busy && !uploading"
              :error="uploadError"
              placeholder="拖入或选择"
              @update:model-value="upload"
            />
          </div>
        </div>
        <div class="style-card__ref-actions">
          <StellaButton variant="text" size="sm" :disabled="busy || style.references.length >= STYLE_LIMITS.references" @click="pickIllustration">从形象里挑一张</StellaButton>
        </div>

        <!-- AI 补全只在只有一张参考图、而且还没有候选时出现 -->
        <div v-if="style.references.length === 1 && style.status !== 'ready' && !completion && !completing" class="style-card__assist">
          <p class="style-card__assist-title">只有一张参考图</p>
          <p class="style-card__note">
            可以让 AI 先看图写出画风描述和外形要点，再画一张正、侧、背三视图当参考。你确认之后才保存。
            会调用一次看图（{{ chatName }}）和一次生图（{{ imageName }}），产生费用。
          </p>
          <StellaButton size="sm" :disabled="busy" @click="complete">让 AI 补全</StellaButton>
        </div>
      </section>

      <section class="style-card__details" aria-label="画风描述与外形要点">
        <div class="style-card__details-head">
          <h4 class="style-card__subtitle">{{ completion ? 'AI 补全的结果' : '画风与外形' }}</h4>
          <StellaBadge v-if="completion" status="warning" text="待你确认" />
        </div>

        <div v-if="completing" class="style-card__progress" role="status">
          <StellaSpinner size="sm" />
          <span>{{ completeStage }}</span>
          <StellaButton variant="ghost" size="sm" @click="cancelComplete">取消</StellaButton>
        </div>
        <StellaAlert v-if="actionError" type="error" :title="actionError.message" :description="actionError.hint" />

        <label class="style-card__field">
          <span>画风描述（可以改）</span>
          <StellaTextarea v-model="form.style_description" :maxlength="STYLE_LIMITS.text" show-count :rows="3" :disabled="busy" placeholder="例如：日系 Q 版，两头身，粗线描边，平涂，透明底" aria-label="画风描述" />
        </label>
        <label class="style-card__field">
          <span>外形要点（可以改）</span>
          <StellaTextarea v-model="form.appearance_points" :maxlength="STYLE_LIMITS.text" show-count :rows="2" :disabled="busy" placeholder="例如：银白长发、羽毛发夹；浅紫眼睛；白色水手服" aria-label="外形要点" />
        </label>

        <TurnaroundPreview v-if="completion" :source="completion.turnaround_token" :load="signal => stickerDrawingService.completionImage(roleId, completion!.turnaround_token, signal)" />

        <div class="style-card__actions">
          <StellaButton v-if="completion" variant="ghost" :disabled="busy" @click="discard">放弃</StellaButton>
          <StellaButton v-if="completion" :disabled="busy" @click="redraw">重画三视图</StellaButton>
          <StellaTooltip :content="confirmBlocker" :disabled="!confirmBlocker">
            <span>
              <!-- 这一屏的主按钮留给下方「画一张」，确认用次按钮 -->
              <StellaButton :loading="saving" :disabled="busy || Boolean(confirmBlocker)" @click="confirm">{{ completion ? '确认，存进形象卡' : style.status === 'ready' ? '保存修改' : '确认形象卡' }}</StellaButton>
            </span>
          </StellaTooltip>
        </div>
        <p class="style-card__note">参考图只发给使用中的生图供应商（{{ imageName }}）；AI 补全时也会发给对话供应商（{{ chatName }}）看图。</p>
      </section>
    </div>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { Close } from '@element-plus/icons-vue'
import {
  feedback,
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaGlassCard,
  StellaIconButton,
  StellaInlineError,
  StellaSkeleton,
  StellaSpinner,
  StellaTextarea,
  StellaTooltip,
  StellaUpload
} from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  STYLE_LIMITS,
  STYLE_STATUS_TEXT,
  stickerDrawingService,
  type StickerStyle,
  type StyleCompletion
} from '@/api/stickerDrawing'
import AuthImage from './AuthImage.vue'
import TurnaroundPreview from './TurnaroundPreview.vue'

/**
 * 表情形象卡（G19b，N12 §3；交互稿第六块）。参考图 1–4 张；只有一张时可以「AI 补全」：
 * 看图写画风描述和外形要点、画一张三视图，候选只预览，确认才保存（PUT 带 turnaround_token）。
 * 状态 empty / draft / ready；向导里上传的参考图在这里是 draft，等用户确认。
 */
const props = defineProps<{ roleId: string; roleName: string; chatName: string; imageName: string }>()
const emit = defineEmits<{ status: [style: StickerStyle] }>()

const style = ref<StickerStyle | null>(null)
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const uploading = ref(false)
const uploadError = ref('')
const saving = ref(false)
const completing = ref(false)
const completion = ref<StyleCompletion | null>(null)
const actionError = ref<RequestFailure | null>(null)
const elapsed = ref(0)
const form = reactive({ style_description: '', appearance_points: '' })
let controller: AbortController | null = null
let ticker: ReturnType<typeof setInterval> | null = null

const busy = computed(() => uploading.value || saving.value || completing.value)
const statusText = computed(() => {
  const value = style.value
  if (!value) return ''
  const count = value.references.length
  return value.status === 'ready' ? `已就绪 · ${count} 张参考图` : STYLE_STATUS_TEXT[value.status]
})
const statusTone = computed(() => (style.value?.status === 'ready' ? 'success' : style.value?.status === 'draft' ? 'warning' : 'info'))
/** AI 补全两步：先看图，再画三视图；只有一个请求，按耗时切换说明 */
const completeStage = computed(() => (elapsed.value < 8 ? '正在看图，写画风描述和外形要点……' : `正在画三视图……已经 ${elapsed.value} 秒，通常 30–120 秒`))
const confirmBlocker = computed(() => {
  const value = style.value
  if (!value?.references.length) return '先上传至少一张参考图'
  if (!form.style_description.trim()) return '写一句画风描述，或者让 AI 补全'
  return ''
})

function fill(value: StickerStyle) {
  style.value = value
  emit('status', value)
}

async function load() {
  loading.value = true
  try {
    const value = await stickerDrawingService.getStyle(props.roleId)
    fill(value)
    form.style_description = value.style_description
    form.appearance_points = value.appearance_points
    loadError.value = null
  } catch (error) {
    loadError.value = requestFailure(error)
  } finally {
    loading.value = false
  }
}

async function upload(file: File | null) {
  if (!file) return
  uploading.value = true
  uploadError.value = ''
  try {
    fill(await stickerDrawingService.uploadReference(props.roleId, file))
  } catch (error) {
    const failure = requestFailure(error)
    uploadError.value = [failure.message, failure.hint].filter(Boolean).join(' ')
  } finally {
    uploading.value = false
  }
}

async function pickIllustration() {
  actionError.value = null
  try {
    fill(await stickerDrawingService.referenceFromAsset(props.roleId, 'illustration'))
  } catch (error) {
    actionError.value = requestFailure(error)
  }
}

async function removeReference(file: string) {
  const ok = await feedback.confirm({ title: '移除这张参考图？', message: '移除后形象卡要重新确认才能画。', confirmText: '移除', danger: true })
  if (!ok) return
  actionError.value = null
  try {
    fill(await stickerDrawingService.deleteReference(props.roleId, file))
  } catch (error) {
    actionError.value = requestFailure(error)
  }
}

function stopTicker() {
  if (ticker) clearInterval(ticker)
  ticker = null
}

async function complete() {
  completing.value = true
  actionError.value = null
  elapsed.value = 0
  ticker = setInterval(() => { elapsed.value += 1 }, 1000)
  controller = new AbortController()
  try {
    const result = await stickerDrawingService.complete(props.roleId, controller.signal)
    completion.value = result
    form.style_description = result.style_description
    form.appearance_points = result.appearance_points
  } catch (error) {
    if (!isCanceled(error)) actionError.value = requestFailure(error)
  } finally {
    stopTicker()
    controller = null
    completing.value = false
  }
}

async function redraw() {
  const ok = await feedback.confirm({ title: '重画三视图？', message: '会再调用一次看图和一次生图，再产生一次费用。', confirmText: '重画' })
  if (ok) await complete()
}

function cancelComplete() {
  controller?.abort()
}

function discard() {
  completion.value = null
  form.style_description = style.value?.style_description ?? ''
  form.appearance_points = style.value?.appearance_points ?? ''
}

async function confirm() {
  if (confirmBlocker.value) return
  saving.value = true
  actionError.value = null
  try {
    fill(await stickerDrawingService.confirm(props.roleId, {
      style_description: form.style_description.trim(),
      appearance_points: form.appearance_points.trim(),
      ...(completion.value ? { turnaround_token: completion.value.turnaround_token } : {})
    }))
    completion.value = null
    feedback.success('形象卡已确认，可以画了')
  } catch (error) {
    actionError.value = requestFailure(error)
  } finally {
    saving.value = false
  }
}

watch(() => props.roleId, () => {
  completion.value = null
  void load()
}, { immediate: true })

onBeforeUnmount(() => {
  controller?.abort()
  stopTicker()
})

defineExpose({ reload: load })
</script>

<style scoped>
.style-card__head,
.style-card__details-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  width: 100%;
}

.style-card__title,
.style-card__subtitle {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.style-card__subtitle {
  font-size: var(--font-size-body);
}

.style-card__body {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: var(--spacing-xl);
}

.style-card__refs,
.style-card__details {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-width: 0;
}

.style-card__note {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.style-card__slots {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-sm);
}

.style-card__slot {
  position: relative;
  aspect-ratio: 1;
}

.style-card__slot.is-empty :deep(.stella-upload),
.style-card__slot.is-empty :deep(.stella-upload__zone) {
  height: 100%;
}

.style-card__slot.is-empty :deep(.stella-upload__zone) {
  justify-content: center;
  padding: var(--spacing-sm);
}

.style-card__slot-tag {
  position: absolute;
  top: var(--spacing-xs);
  left: var(--spacing-xs);
}

.style-card__slot-remove {
  position: absolute;
  top: var(--spacing-xs);
  right: var(--spacing-xs);
}

.style-card__ref-actions {
  display: flex;
}

.style-card__assist {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-xs);
  padding: var(--spacing-md);
  border: 1px solid var(--color-primary-cyan);
  border-radius: var(--radius-md);
}

.style-card__assist-title {
  margin: 0;
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.style-card__progress {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-text-secondary);
}

.style-card__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  color: var(--color-text-secondary);
}

.style-card__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

@media (max-width: 960px) {
  .style-card__body {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
