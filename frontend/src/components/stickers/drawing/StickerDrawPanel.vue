<template>
  <div class="draw-panel">
    <StellaGlassCard padding="lg" class="draw-panel__form">
      <template #header>
        <h3 class="draw-panel__title">画一张</h3>
      </template>

      <!-- 画不了：写明原因并给出入口（形象卡没确认 / 没有生图供应商 / 不能带参考图） -->
      <StellaAlert v-if="blocker" type="warning" :title="blocker.text">
        <template #actions>
          <StellaButton size="sm" @click="goFix">{{ blocker.action }}</StellaButton>
        </template>
      </StellaAlert>

      <div class="draw-panel__fields">
        <div class="draw-panel__field">
          <div class="draw-panel__field-head">
            <span>想画什么</span>
            <StellaButton variant="secondary" size="sm" :loading="polishing" :disabled="drawing || Boolean(blocker)" @click="polish">AI 润色</StellaButton>
          </div>
          <StellaTextarea
            v-model="prompt"
            :maxlength="PROMPT_MAX"
            show-count
            :autosize="{ minRows: 4, maxRows: 10 }"
            :disabled="drawing || polishing"
            :error="Boolean(polishFailure)"
            placeholder="用自己的话写，例如：拿着键盘喊 token 来。形象卡里的样子、透明底、单个角色会自动保持。"
            aria-label="想画什么"
          />
          <StellaInlineError v-if="polishFailure" :error="polishFailure" />
          <span v-else class="draw-panel__hint">
            「AI 润色」会结合形象卡和{{ roleName }}的人设，把你的话改写成具体的动作、表情和构图；空着也能点，让它想一个。
          </span>
        </div>
        <label class="draw-panel__field">
          <span>配字（可选，最多 {{ CAPTION_MAX }} 个字）</span>
          <StellaInput v-model="caption" :disabled="drawing" placeholder="例如：才、才没有呢" :error="captionError ?? false" aria-label="配字" />
          <span class="draw-panel__hint">{{ captionLength(caption) }} / {{ CAPTION_MAX }}。字会画进图里，模型写中文可能有错字，生成后请看一眼。</span>
        </label>
        <!-- Q14：情绪和场景保留但不必填，入库时自动识别 -->
        <StellaCollapse v-model="tagsOpen" :items="[{ name: 'tags', title: '标签', description: tagsSummary }]">
          <template #tags>
            <div class="draw-panel__tag-fields">
              <label class="draw-panel__field">
                <span>情绪</span>
                <StellaSelect v-model="emotion" :options="EMOTION_OPTIONS" placeholder="不选，自动识别" clearable :disabled="drawing" aria-label="情绪" />
              </label>
              <label class="draw-panel__field">
                <span>场景</span>
                <StellaSelect v-model="scene" :options="SCENE_OPTIONS" placeholder="不选，自动识别" clearable :disabled="drawing" aria-label="场景" />
              </label>
            </div>
          </template>
        </StellaCollapse>
      </div>

      <template #footer>
        <div class="draw-panel__footer">
          <span class="draw-panel__hint">每次都带形象卡的全部参考图，会调用生图供应商（{{ imageName }}），产生费用。</span>
          <StellaTooltip :content="drawBlocker" :disabled="!drawBlocker">
            <span>
              <StellaButton variant="primary" :loading="drawing" :disabled="Boolean(drawBlocker)" @click="draw">画一张</StellaButton>
            </span>
          </StellaTooltip>
        </div>
      </template>
    </StellaGlassCard>

    <StellaGlassCard padding="lg" class="draw-panel__preview">
      <template #header>
        <h3 class="draw-panel__title">预览</h3>
      </template>

      <div v-if="drawing" class="draw-panel__progress" role="status">
        <StellaSpinner />
        <span>正在画，通常 30–120 秒，参考图越多越慢 · 已经 {{ elapsed }} 秒</span>
        <StellaButton variant="ghost" size="sm" @click="cancel">取消</StellaButton>
      </div>
      <div v-else-if="failure" class="draw-panel__failed">
        <StellaAlert type="error" :title="failure.message" :description="failureText" />
        <div class="draw-panel__actions">
          <StellaButton variant="text" size="sm" @click="router.push('/diagnostics')">在运行日志里查看</StellaButton>
          <StellaButton size="sm" :disabled="Boolean(drawBlocker)" @click="draw">再画一次</StellaButton>
        </div>
      </div>
      <div v-else-if="result" class="draw-panel__result">
        <StellaAlert
          v-if="result.background_removed === false"
          class="draw-panel__wide"
          type="warning"
          title="没能去掉背景"
          description="生图供应商给的图不是透明底，本地去白底也没成功，预览是原图。可以重画一次，或者照样存进表情库。"
        />
        <div class="draw-panel__image">
          <AuthImage :source="result.draw_token" :load="signal => stickerDrawingService.drawImage(roleId, result!.draw_token, signal)" :alt="previewName" />
          <StellaBadge class="draw-panel__ai-tag" status="warning" text="AI 画的" />
        </div>
        <div class="draw-panel__meta">
          <StellaBadge status="info" text="静态 PNG · 以图片发出" />
          <template v-if="drawn?.emotion || drawn?.scene">
            <span class="draw-panel__hint">你选的标签{{ drawn.emotion && drawn.scene ? '' : '（没选的那个入库时自动识别）' }}：</span>
            <div class="draw-panel__tags">
              <StellaBadge v-if="drawn.emotion" :text="EMOTION_LABELS[drawn.emotion]" />
              <StellaBadge v-if="drawn.scene" :text="SCENE_LABELS[drawn.scene]" />
            </div>
          </template>
          <span v-else class="draw-panel__hint">标签：存进表情库时自动识别；对话模型看不了图的话进「待打标签」。</span>
          <span class="draw-panel__hint">存进{{ roleName }}的表情包</span>
        </div>
        <div class="draw-panel__actions">
          <StellaButton variant="ghost" :disabled="saving" @click="dismiss">不要了</StellaButton>
          <StellaButton :disabled="saving" @click="redraw">重画</StellaButton>
          <StellaButton :loading="saving" @click="save">存进表情库</StellaButton>
        </div>
      </div>
      <StellaEmpty v-else size="sm" title="还没有画" description="写好想画什么后点「画一张」。画好的图先在这里预览，满意了再存进表情库。" />
    </StellaGlassCard>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  feedback,
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCollapse,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaInput,
  StellaSelect,
  StellaSpinner,
  StellaTextarea,
  StellaTooltip
} from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { EMOTION_LABELS, SCENE_LABELS, STICKER_EMOTIONS, STICKER_SCENES, type StickerEmotion, type StickerScene } from '@/api/stickers'
import {
  CAPTION_MAX,
  captionLength,
  DRAW_TIMEOUT_CODES,
  PROMPT_MAX,
  stickerDrawingService,
  UNAVAILABLE_TEXT,
  type DrawingUnavailableReason,
  type DrawResult
} from '@/api/stickerDrawing'
import { failureReasonText } from '@/utils/providers'
import AuthImage from './AuthImage.vue'

/**
 * 画一张（G19c → v1.1.6 G23，N12 第三稿 D20、D21、D23）。自己写「想画什么」（≤ 500 字），可以先「AI 润色」；
 * 情绪和场景折叠在「标签」里，可不填，入库时自动识别（Q14）。配字可选（≤ 8 个字）。
 * 服务端套固定外框、带全部参考图画，最长 180 秒；先预览，「存进表情库」才入库（source=ai_drawn、send_mode=image）。
 * 画不了的原因来自伴侣现画设置的 unavailable_reason（手动画同样适用），由父组件传入。
 */
const props = defineProps<{ roleId: string; roleName: string; imageName: string; unavailable: DrawingUnavailableReason | null }>()
const emit = defineEmits<{ saved: []; 'open-style': [] }>()

const router = useRouter()
const EMOTION_OPTIONS = STICKER_EMOTIONS.map(value => ({ value, label: EMOTION_LABELS[value] }))
const SCENE_OPTIONS = STICKER_SCENES.map(value => ({ value, label: SCENE_LABELS[value] }))

const prompt = ref('')
const emotion = ref<StickerEmotion | null>(null)
const scene = ref<StickerScene | null>(null)
const caption = ref('')
const tagsOpen = ref<string[]>([])
const polishing = ref(false)
const polishFailure = ref<RequestFailure | null>(null)
const drawing = ref(false)
const saving = ref(false)
const elapsed = ref(0)
const result = ref<DrawResult | null>(null)
/** 这张预览是按什么画的：表单之后可能被改，「重画」和标签以画的时候为准 */
const drawn = ref<{ prompt: string; emotion: StickerEmotion | null; scene: StickerScene | null; caption: string } | null>(null)
const failure = ref<RequestFailure | null>(null)
let controller: AbortController | null = null
let polishController: AbortController | null = null
let ticker: ReturnType<typeof setInterval> | null = null

const blocker = computed(() => (props.unavailable ? UNAVAILABLE_TEXT[props.unavailable] : null))
const captionError = computed(() => (captionLength(caption.value) > CAPTION_MAX ? `最多 ${CAPTION_MAX} 个字` : null))
const drawBlocker = computed(() => {
  if (blocker.value) return blocker.value.text
  if (polishing.value) return '正在润色'
  if (!prompt.value.trim()) return '先写想画什么，或者点「AI 润色」让它想一个'
  if ([...prompt.value.trim()].length > PROMPT_MAX) return `最多 ${PROMPT_MAX} 个字`
  if (captionError.value) return captionError.value
  return ''
})
const previewName = computed(() => {
  const value = drawn.value
  return value ? [props.roleName, value.emotion ? EMOTION_LABELS[value.emotion] : '', value.caption].filter(Boolean).join(' · ') : ''
})
const tagsSummary = computed(() => {
  const picked = [emotion.value ? EMOTION_LABELS[emotion.value] : '', scene.value ? SCENE_LABELS[scene.value] : ''].filter(Boolean)
  return picked.length ? picked.join(' · ') : '可不填，入库时自动识别'
})
const failureText = computed(() => {
  const value = failure.value
  if (!value) return ''
  // D23（K25）：details.reason 区分自己的总时限、上游超时、连接断开
  const reason = failureReasonText(value)
  const base = [reason ? `${reason}。` : '', value.hint ?? ''].filter(Boolean).join('')
  // 等满时限的失败给出能做的事：参考图越多越慢
  const slow = DRAW_TIMEOUT_CODES.has(value.code) ? '参考图越多越慢，可以在形象卡里减少参考图后再试。' : ''
  // 手动画不计入「伴侣现画」的每日上限（N12 §4）
  return [base, slow, '手动画不计入「伴侣现画」的每日上限。'].filter(Boolean).join(' ')
})

function stopTicker() {
  if (ticker) clearInterval(ticker)
  ticker = null
}

async function draw() {
  if (drawBlocker.value || drawing.value) return
  const request = { prompt: prompt.value.trim(), emotion: emotion.value, scene: scene.value, caption: caption.value.trim() }
  drawing.value = true
  failure.value = null
  result.value = null
  elapsed.value = 0
  ticker = setInterval(() => { elapsed.value += 1 }, 1000)
  controller = new AbortController()
  try {
    result.value = await stickerDrawingService.draw(props.roleId, {
      prompt: request.prompt,
      ...(request.caption ? { caption: request.caption } : {}),
      ...(request.emotion ? { emotion: request.emotion } : {}),
      ...(request.scene ? { scene: request.scene } : {})
    }, controller.signal)
    drawn.value = request
  } catch (error) {
    if (!isCanceled(error)) failure.value = requestFailure(error)
  } finally {
    stopTicker()
    controller = null
    drawing.value = false
  }
}

function cancel() {
  controller?.abort()
}

/** D21：润色结果覆盖文本框；里面已经有用户写的内容时先确认 */
async function polish() {
  if (polishing.value) return
  const current = prompt.value.trim()
  polishFailure.value = null
  polishing.value = true
  polishController = new AbortController()
  try {
    const polished = await stickerDrawingService.polishPrompt(props.roleId, current, polishController.signal)
    if (current && polished !== current) {
      const ok = await feedback.confirm({
        title: '用润色后的描述替换你写的？',
        message: polished,
        confirmText: '替换',
        cancelText: '保留我写的'
      })
      if (!ok) return
    }
    prompt.value = polished
  } catch (error) {
    if (!isCanceled(error)) polishFailure.value = requestFailure(error)
  } finally {
    polishing.value = false
    polishController = null
  }
}

async function redraw() {
  const ok = await feedback.confirm({ title: '重画一张？', message: '会再调用一次生图供应商，再产生一次费用。这张预览会丢掉。', confirmText: '重画' })
  if (!ok || !drawn.value) return
  prompt.value = drawn.value.prompt
  emotion.value = drawn.value.emotion
  scene.value = drawn.value.scene
  caption.value = drawn.value.caption
  await draw()
}

function dismiss() {
  result.value = null
  drawn.value = null
}

async function save() {
  const value = result.value
  if (!value) return
  saving.value = true
  try {
    const saved = await stickerDrawingService.saveDraw(props.roleId, value.draw_token)
    // Q14：没选标签的入库时自动识别；识别不了的进「待打标签」
    if (saved.send_mode === 'untagged') {
      feedback.warning(`已存进${props.roleName}的表情包，但没能自动识别标签，到表情墙「待打标签」里补上`)
    } else {
      const tags = [...saved.emotions.map(item => EMOTION_LABELS[item] ?? item), ...saved.scenes.map(item => SCENE_LABELS[item] ?? item)]
      feedback.success(`已存进${props.roleName}的表情包${tags.length ? ` · ${tags.join(' · ')}` : ''}`)
    }
    result.value = null
    drawn.value = null
    emit('saved')
  } catch (error) {
    failure.value = requestFailure(error)
    result.value = null
  } finally {
    saving.value = false
  }
}

function goFix() {
  const target = blocker.value?.to
  if (target) void router.push(target)
  else emit('open-style')
}

watch(() => props.roleId, () => {
  controller?.abort()
  polishController?.abort()
  prompt.value = ''
  polishFailure.value = null
  dismiss()
  failure.value = null
})

onBeforeUnmount(() => {
  controller?.abort()
  polishController?.abort()
  stopTicker()
})
</script>

<style scoped>
.draw-panel {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: var(--spacing-lg);
  align-items: start;
}

.draw-panel__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.draw-panel__fields {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.draw-panel__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  color: var(--color-text-secondary);
}

.draw-panel__field-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.draw-panel__tag-fields {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: var(--spacing-md);
}

.draw-panel__hint {
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.draw-panel__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  width: 100%;
}

.draw-panel__progress {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  min-height: 160px;
  justify-content: center;
  color: var(--color-text-secondary);
}

.draw-panel__failed,
.draw-panel__result {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.draw-panel__result {
  display: grid;
  grid-template-columns: 180px minmax(0, 1fr);
}

.draw-panel__wide {
  grid-column: 1 / -1;
}

.draw-panel__image {
  position: relative;
  aspect-ratio: 1;
}

.draw-panel__ai-tag {
  position: absolute;
  top: var(--spacing-xs);
  right: var(--spacing-xs);
}

.draw-panel__meta {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-xs);
}

.draw-panel__tags {
  display: flex;
  gap: var(--spacing-xs);
}

.draw-panel__actions {
  grid-column: 1 / -1;
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

@media (max-width: 960px) {
  .draw-panel {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
