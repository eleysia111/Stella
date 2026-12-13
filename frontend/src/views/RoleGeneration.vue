<template>
  <div class="role-generation">
    <StellaButton variant="text" :icon="ArrowLeft" class="role-generation__back" @click="router.push('/roles')">角色库</StellaButton>

    <StellaSkeleton v-if="loading" :rows="8" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="load" />

    <template v-else-if="role">
      <header class="role-generation__head">
        <div>
          <h1 class="role-generation__title">{{ role.status === 'draft' ? '新建角色' : '用生成链改写' }} · {{ role.name }}</h1>
          <p v-if="session" class="role-generation__meta">
            起点：{{ sourceText }} · 已采纳 {{ acceptedCount }} / {{ session.steps.length }}
          </p>
        </div>
        <div class="role-generation__head-actions">
          <RouteButton
            v-if="role.status === 'draft'"
            :to="`/roles/new?draft=${role.role_id}&step=2`"
            size="sm"
            variant="ghost"
            unavailable-text="新建向导还没有开放"
          >
            改用笔记本手写
          </RouteButton>
          <StellaButton v-if="session" variant="text" size="sm" :disabled="discarding" @click="discard">放弃生成</StellaButton>
        </div>
      </header>

      <StellaAlert
        v-if="session?.existing_reference"
        type="warning"
        title="这会整体改写现有角色"
        :description="session.existing_reference === 'included' ? '原来的设定只作为每一步的参考，保存时会替换角色文件。' : '原来的角色包读不出来，这次相当于从头写。'"
      />

      <!-- 还没有会话：从一句话、关键词或图片起步（B5 §4 POST） -->
      <StellaGlassCard v-if="!session" padding="lg" title="从一句话开始">
        <div class="role-generation__start">
          <p class="role-generation__muted">给得很少也可以。每一步模型只出候选，你采纳了才算数，采纳前随时可以再抽、改写。</p>
          <label class="role-generation__field">
            <span>一句话描述她</span>
            <StellaTextarea v-model="start.text" :maxlength="SOURCE_TEXT_MAX" :autosize="{ minRows: 2, maxRows: 6 }" placeholder="例如：住在海边小镇、开旧书店的女孩" aria-label="一句话描述" />
          </label>
          <label class="role-generation__field">
            <span>关键词（可空，用逗号或空格隔开，最多 {{ KEYWORDS_MAX }} 个）</span>
            <StellaInput v-model="start.keywords" :error="keywordError ?? false" placeholder="慢热、旧书、海风" aria-label="关键词" />
          </label>
          <div class="role-generation__field">
            <span>一张图片（可空）</span>
            <StellaUpload v-model="start.image" accept=".png,.jpg,.jpeg,.webp" :max-size="IMAGE_MAX_BYTES" placeholder="把图片拖到这里，或点击选择（PNG / JPEG / WebP，5 MB 以内）" />
            <span class="role-generation__muted">用图片起步需要模型支持识图；不支持时第一步会提示你改用文字。图片只用来写外貌，不做身份识别。</span>
          </div>
          <StellaAlert v-if="startFailure" type="error" :title="startFailure.message" :description="startFailure.hint" />
        </div>
        <template #footer>
          <div class="role-generation__start-footer">
            <StellaButton variant="primary" :loading="starting" :disabled="!canStart" @click="createSession">开始生成</StellaButton>
          </div>
        </template>
      </StellaGlassCard>

      <div v-else class="role-generation__layout">
        <nav class="role-generation__steps" aria-label="生成链步骤">
          <StellaButton
            v-for="item in session.steps"
            :key="item.step"
            variant="ghost"
            class="role-generation__step"
            :class="{ 'is-current': current === item.step }"
            :aria-current="current === item.step ? 'step' : undefined"
            @click="go(item.step)"
          >
            <span class="role-generation__step-index" :class="`is-${item.status}`">{{ item.index }}</span>
            <span class="role-generation__step-title">{{ item.title }}</span>
            <span class="role-generation__step-state">{{ stepState(item) }}</span>
          </StellaButton>
          <!-- v1.1.3（§2.2 第 12 条）：新建时也能设定表情包；只在前端，不进生成会话，可以跳过 -->
          <StellaButton
            variant="ghost"
            class="role-generation__step"
            :class="{ 'is-current': current === STICKERS }"
            :aria-current="current === STICKERS ? 'step' : undefined"
            @click="go(STICKERS)"
          >
            <span class="role-generation__step-index">10</span>
            <span class="role-generation__step-title">表情包</span>
            <span class="role-generation__step-state">{{ stickerCount ? `${stickerCount} 张` : '可跳过' }}</span>
          </StellaButton>
          <StellaButton
            variant="ghost"
            class="role-generation__step"
            :class="{ 'is-current': current === ASSEMBLY }"
            :aria-current="current === ASSEMBLY ? 'step' : undefined"
            @click="go(ASSEMBLY)"
          >
            <span class="role-generation__step-index">11</span>
            <span class="role-generation__step-title">组装与校验</span>
            <span class="role-generation__step-state">{{ session.can_assemble ? '' : '待复核' }}</span>
          </StellaButton>
        </nav>

        <StellaGlassCard v-if="current === STICKERS" padding="lg">
          <template #header>
            <div class="role-generation__stickers-head">
              <h2 class="role-generation__stickers-title">10 表情包</h2>
              <p class="role-generation__stickers-hint">给{{ role.name }}配表情包：导入后自动识别格式、打标签。表情只属于她。可以跳过，以后在角色工坊的「表情包」里再加。</p>
            </div>
          </template>
          <StyleReferenceUpload :role-id="role.role_id" :role-name="role.name" />
          <StickerLibrary :role-id="role.role_id" :role-name="role.name" primary-import @counts="value => (stickerCount = value)" />
          <template #footer>
            <div class="role-generation__stickers-footer">
              <StellaButton v-if="!stickerCount" variant="ghost" @click="go(ASSEMBLY)">这一步先跳过</StellaButton>
              <StellaButton :variant="stickerCount ? 'primary' : 'secondary'" @click="go(ASSEMBLY)">进入组装</StellaButton>
            </div>
          </template>
        </StellaGlassCard>
        <GenerationAssembly
          v-else-if="current === ASSEMBLY"
          :role-id="role.role_id"
          :role-name="role.name"
          :session="session"
          :titles="titles"
          @goto="go"
          @applied="onApplied"
        />
        <GenerationStepPanel
          v-else-if="currentStep"
          :key="currentStep.step"
          :role-id="role.role_id"
          :step="currentStep"
          :steps="session?.steps ?? []"
          :prompt-version="session?.prompt_version ?? null"
          :titles="titles"
          :next-label="nextLabel"
          @session="value => (session = value)"
          @reload="refresh"
          @next="goNext"
        />
      </div>
    </template>

    <StellaModal :visible="Boolean(finished)" title="角色已保存" width="440px" @update:visible="value => !value && goLibrary()">
      <StellaAlert v-if="finished" type="success" :title="`${finished.name}已加入角色库。`" description="笔记本也一起生成了，以后在角色工坊里修改。她还没有启用。" />
      <template #footer>
        <StellaButton @click="goLibrary">去角色库</StellaButton>
        <StellaButton variant="primary" @click="activateNow">立即启用</StellaButton>
      </template>
    </StellaModal>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowLeft } from '@element-plus/icons-vue'
import {
  feedback,
  StellaAlert,
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaInput,
  StellaModal,
  StellaSkeleton,
  StellaTextarea,
  StellaUpload
} from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import GenerationAssembly from '@/components/studio/generation/GenerationAssembly.vue'
import StickerLibrary from '@/components/stickers/StickerLibrary.vue'
import StyleReferenceUpload from '@/components/stickers/drawing/StyleReferenceUpload.vue'
import GenerationStepPanel from '@/components/studio/generation/GenerationStepPanel.vue'
import { requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type RoleDetail } from '@/api/roleStudio'
import type { RegistryRole } from '@/api/roles'
import {
  IMAGE_MAX_BYTES,
  readImageBase64,
  KEYWORD_LENGTH_MAX,
  KEYWORDS_MAX,
  newOperationId,
  roleGenerationService,
  SOURCE_TEXT_MAX,
  type GenerationApplyResult,
  type GenerationCreateInput,
  type GenerationSession,
  type GenerationStepView
} from '@/api/roleGeneration'
import { useRolesStore } from '@/stores/roles'

/**
 * 角色生成链 `/roles/:roleId/generate`（v1.1 G2，B5 契约 + V1.1-PLAN §4.1、§4.2 D5）。
 * 新建角色在向导第 1 步建好草稿后进这里；九步 + 组装。地址带 ?step= 可以续上。
 * 生成链负责新建，写包时同时产出笔记本作为可读视图，之后的修改在角色工坊里做（§4.1 裁决）。
 */
const ASSEMBLY = 'assembly'
/** 第 10 步「表情包（可选）」：前端页面，读写表情库接口（N11 §3.2，草稿角色可用），不属于生成会话 */
const STICKERS = 'stickers'

const route = useRoute()
const router = useRouter()
const rolesStore = useRolesStore()

const roleId = computed(() => String(route.params.roleId ?? ''))
const role = ref<RoleDetail | null>(null)
const session = ref<GenerationSession | null>(null)
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const current = ref<string>('appearance')
const discarding = ref(false)
const finished = ref<RegistryRole | null>(null)
const stickerCount = ref(0)

const start = reactive<{ text: string; keywords: string; image: File | null }>({ text: '', keywords: '', image: null })
const starting = ref(false)
const startFailure = ref<RequestFailure | null>(null)

const titles = computed<Record<string, string>>(() => Object.fromEntries((session.value?.steps ?? []).map(item => [item.step, item.title])))
const currentStep = computed(() => session.value?.steps.find(item => item.step === current.value) ?? null)
const acceptedCount = computed(() => session.value?.steps.filter(item => item.status === 'accepted').length ?? 0)

const keywordList = computed(() => start.keywords.split(/[,，、\s]+/).map(item => item.trim()).filter(Boolean))
const keywordError = computed(() => {
  if (keywordList.value.length > KEYWORDS_MAX) return `最多 ${KEYWORDS_MAX} 个关键词`
  if (keywordList.value.some(item => item.length > KEYWORD_LENGTH_MAX)) return `每个关键词最多 ${KEYWORD_LENGTH_MAX} 个字`
  return null
})
const canStart = computed(() => !starting.value && !keywordError.value && Boolean(start.text.trim() || keywordList.value.length || start.image))

const sourceText = computed(() => {
  const source = session.value?.source
  if (!source) return ''
  const parts = [source.text ? `「${source.text}」` : '', source.keywords.length ? `关键词 ${source.keywords.join('、')}` : '', source.image ? '一张图片' : '']
  return parts.filter(Boolean).join(' + ')
})

const nextLabel = computed(() => {
  const steps = session.value?.steps ?? []
  const index = steps.findIndex(item => item.step === current.value)
  const next = steps[index + 1]
  return next ? `进入第 ${next.index} 步` : '进入表情包'
})

function stepState(item: GenerationStepView) {
  if (item.status === 'accepted') return '已采纳'
  if (item.status === 'stale') return '需复核'
  if (item.step === 'people') return '你来填'
  if (item.candidate || item.candidates?.length) return '有候选'
  if (!item.ready) return '未开始'
  return item.optional ? '可跳过' : '待生成'
}

/** 默认停在第一个需要处理的步骤：需复核 > 依赖已就绪但没采纳的；都完成就到组装 */
function firstPending(value: GenerationSession) {
  const stale = value.steps.find(item => item.status === 'stale')
  if (stale) return stale.step
  const open = value.steps.find(item => item.ready && item.status === 'empty' && !item.optional)
  return open?.step ?? ASSEMBLY
}

function go(step: string) {
  current.value = step
  router.replace({ query: { ...route.query, step } })
}

function goNext() {
  const steps = session.value?.steps ?? []
  const index = steps.findIndex(item => item.step === current.value)
  go(steps[index + 1]?.step ?? STICKERS)
}

async function load() {
  loading.value = true
  loadError.value = null
  try {
    role.value = await roleStudioService.getRole(roleId.value)
    session.value = await fetchSession()
    if (session.value) {
      const requested = typeof route.query.step === 'string' ? route.query.step : ''
      const valid = requested === ASSEMBLY || requested === STICKERS || session.value.steps.some(item => item.step === requested)
      current.value = valid ? requested : firstPending(session.value)
    }
  } catch (failure) {
    loadError.value = requestFailure(failure)
  } finally {
    loading.value = false
  }
}

/** 没有会话（404）不是错误：显示起步表单 */
async function fetchSession(): Promise<GenerationSession | null> {
  try {
    return await roleGenerationService.get(roleId.value)
  } catch (failure) {
    if (requestFailure(failure).code === 'GENERATION_SESSION_NOT_FOUND') return null
    throw failure
  }
}

async function refresh() {
  try {
    session.value = await fetchSession()
  } catch (failure) {
    feedback.error(requestFailure(failure).message)
  }
}

async function createSession() {
  starting.value = true
  startFailure.value = null
  try {
    const text = start.text.trim()
    const keywords = keywordList.value
    const present = [text && 'text', keywords.length && 'keywords', start.image && 'image'].filter(Boolean) as ('text' | 'keywords' | 'image')[]
    const input: GenerationCreateInput = { source_kind: present.length > 1 ? 'mixed' : present[0] }
    if (text) input.text = text
    if (keywords.length) input.keywords = keywords
    if (start.image) {
      const type = start.image.type as 'image/png' | 'image/jpeg' | 'image/webp'
      input.image = { media_type: type, data: await readImageBase64(start.image) }
    }
    session.value = await roleGenerationService.create(roleId.value, input, newOperationId())
    go('appearance')
  } catch (failure) {
    startFailure.value = requestFailure(failure)
  } finally {
    starting.value = false
  }
}

async function discard() {
  const confirmed = await feedback.confirm({
    title: '放弃这次生成',
    message: '已采纳的各步内容会被清掉，角色文件不受影响。之后可以重新从一句话开始。',
    confirmText: '放弃生成',
    danger: true
  })
  if (!confirmed) return
  discarding.value = true
  try {
    await roleGenerationService.discard(roleId.value)
    session.value = null
    router.replace({ query: {} })
  } catch (failure) {
    feedback.error(requestFailure(failure).message)
  } finally {
    discarding.value = false
  }
}

/** 写包成功：草稿转正式（未启用）；已是正式角色的只提示结果 */
async function onApplied(result: GenerationApplyResult) {
  if (!role.value) return
  if (role.value.status !== 'draft') {
    feedback.success(result.requires_restart ? '已保存，重启伴侣后生效' : '已保存')
    await Promise.all([rolesStore.load(), refresh()])
    return
  }
  try {
    finished.value = await roleStudioService.finalize(role.value.role_id)
    await rolesStore.load()
  } catch (failure) {
    const normalized = requestFailure(failure)
    feedback.error(normalized.hint ? `${normalized.message}${normalized.hint}` : normalized.message)
  }
}

function goLibrary() {
  finished.value = null
  router.push('/roles')
}

function activateNow() {
  const id = finished.value?.role_id
  finished.value = null
  router.push('/roles')
  if (id) rolesStore.requestSwitch(id)
}

watch(roleId, () => void load())
onMounted(() => {
  void load()
  rolesStore.ensureLoaded()
})

</script>

<style scoped>
.role-generation {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.role-generation__back {
  align-self: flex-start;
}

.role-generation__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.role-generation__title {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.role-generation__meta,
.role-generation__muted {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.role-generation__head-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.role-generation__start {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.role-generation__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.role-generation__start-footer {
  display: flex;
  justify-content: flex-end;
  width: 100%;
}

.role-generation__layout {
  display: grid;
  grid-template-columns: 240px minmax(0, 1fr);
  gap: var(--spacing-lg);
  align-items: start;
}

.role-generation__steps {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  position: sticky;
  top: var(--spacing-md);
}

.role-generation__step {
  width: 100%;
  justify-content: flex-start;
  /* 抵消 Element 相邻按钮的左外边距，竖排时每项对齐 */
  margin-left: 0;
}

.role-generation__step :deep(> span) {
  display: flex;
  flex: 1;
  align-items: center;
  gap: var(--spacing-sm);
}

.role-generation__step.is-current {
  --el-button-bg-color: var(--color-primary-tint);
  --el-button-hover-bg-color: var(--color-primary-tint);
  --el-button-text-color: var(--color-primary-pressed);
}

.role-generation__step-index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--spacing-lg);
  height: var(--spacing-lg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-full);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.role-generation__step-index.is-accepted {
  border-color: var(--color-success);
  color: var(--color-success);
}

.role-generation__step-index.is-stale {
  border-color: var(--color-warning);
  color: var(--color-warning);
}

.role-generation__step-title {
  flex: 1;
  text-align: left;
}

.role-generation__step-state {
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-regular);
  color: var(--color-text-tertiary);
}

@media (max-width: 900px) {
  .role-generation__layout {
    grid-template-columns: 1fr;
  }

  .role-generation__steps {
    position: static;
  }
}

.role-generation__stickers-head {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.role-generation__stickers-title {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.role-generation__stickers-hint {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-tertiary);
}

.role-generation__stickers-footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
  width: 100%;
}
</style>
