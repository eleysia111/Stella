<template>
  <div class="role-wizard">
    <StellaButton variant="text" :icon="ArrowLeft" class="role-wizard__back" @click="router.push('/roles')">角色库</StellaButton>

    <StellaSkeleton v-if="loading" :rows="6" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="loadDraft" />
    <StellaAlert
      v-else-if="draft && draft.status !== 'draft'"
      type="info"
      :title="`「${draft.name}」已经不是草稿了`"
      description="它已经完成，到角色工作室继续编辑。"
    >
      <template #actions>
        <StellaButton size="sm" @click="router.push(`/roles/${draft.role_id}/studio`)">去角色工作室</StellaButton>
      </template>
    </StellaAlert>

    <template v-else>
      <StellaGlassCard padding="lg">
        <div class="role-wizard__head">
          <StellaSteps :active="step" :steps="STEPS" aria-label="新建角色步骤" @change="goTo" />
          <p v-if="draft" class="role-wizard__saved">
            草稿「{{ draft.name }}」会自动保存，关掉窗口后可以从角色库回到这里。
          </p>
        </div>
      </StellaGlassCard>

      <StellaGlassCard padding="lg">
        <WizardBasics v-if="step === 0" ref="basics" :draft="draft" />

        <template v-else-if="draft">
          <!-- 第 2 步：和工坊同一套章节，一章一章往下走；只有「她是谁」必填 -->
          <template v-if="step === 1">
            <StellaSkeleton v-if="nb.loading.value && !nb.view.value" :rows="6" />
            <StellaInlineError v-else-if="nb.loadError.value && !nb.view.value" :error="nb.loadError.value" :retry="() => nb.load()" />
            <template v-else-if="chapter">
              <div class="role-wizard__progress">
                <span>第 {{ chapterIndex + 1 }} / {{ nb.definitions.value.length }} 章</span>
                <span v-if="!chapter.required">这一章可以先空着，之后在角色工坊里再写。</span>
              </div>
              <StellaAlert
                v-if="nb.saveError.value"
                type="error"
                :title="nb.saveError.value.message"
                :description="nb.saveError.value.hint ?? '你写的内容还在这里，可以再试一次。'"
              >
                <template v-if="nb.saveError.value.code === 'NOTEBOOK_VERSION_CONFLICT'" #actions>
                  <StellaButton size="sm" @click="nb.load({ keepLocal: true })">重新读取并保留我的修改</StellaButton>
                </template>
              </StellaAlert>
              <NotebookChapterPaper
                :key="chapter.id"
                v-model="nb.draft.value[chapter.id]"
                :role-id="draft.role_id"
                :definition="chapter"
                :versions="nb.versions.value"
                :issues="nb.issuesByChapter.value.get(chapter.id) ?? []"
                :dirty="nb.dirtyChapters.value.includes(chapter.id)"
                :disabled="busy"
                @open-assets="goTo(CONFIRM_STEP)"
              />
            </template>
          </template>

          <!-- 第 3 步（v1.1.3 G17，§2.2 第 12 条）：表情包可选，可以跳过；导入进行中离开不打断后端任务 -->
          <template v-else-if="step === STICKER_STEP">
            <StyleReferenceUpload :role-id="draft.role_id" :role-name="draft.name" />
            <StickerLibrary :role-id="draft.role_id" :role-name="draft.name" primary-import @counts="value => (stickerCount = value)" />
          </template>

          <template v-else-if="step === CONFIRM_STEP">
            <!-- 笔记应用失败：按章节列出，点一下回到那一章 -->
            <StellaAlert
              v-if="issueChapters.length"
              type="error"
              title="还有内容要补齐"
              description="角色设定没有改动。点下面的章节回去补，补完再点「完成」。"
            >
              <template #actions>
                <StellaButton v-for="item in issueChapters" :key="item.id" size="sm" @click="openChapter(item.id)">
                  {{ item.title }}
                </StellaButton>
              </template>
            </StellaAlert>
            <StellaInlineError v-else-if="nb.applyError.value && !avatarMissing" :error="nb.applyError.value" :retry="finish" />
            <StellaAlert v-if="nb.applyWaiting.value" type="info" title="正在转换为角色设定" description="完成后会自动继续。" />
            <p v-if="avatarMissing" class="role-wizard__avatar-issue" role="alert">请上传一张头像，这是新建角色唯一必须的图片。</p>
            <WizardConfirm :draft="draft" :issues="finalizeIssues" :notebook="nb.draft.value" :definitions="nb.definitions.value" />
          </template>
        </template>

        <template #footer>
          <StellaButton v-if="draft" variant="text" :disabled="busy" @click="discard">删除草稿</StellaButton>
          <span class="role-wizard__spacer" />
          <StellaButton v-if="step > 0" :disabled="busy" @click="back">{{ step === 1 && chapterIndex > 0 ? '上一章' : '上一步' }}</StellaButton>
          <StellaButton
            v-if="step === 1 && chapterIndex < lastChapter"
            variant="ghost"
            :disabled="busy || !nb.draft.value.identity.trim()"
            @click="skipToConfirm"
          >
            跳到形象与确认
          </StellaButton>
          <StellaButton v-if="step === STICKER_STEP && !stickerCount" variant="ghost" :disabled="busy" @click="next">这一步先跳过</StellaButton>
          <StellaButton v-if="step < STEP_TITLES.length - 1" :variant="step === STICKER_STEP ? 'secondary' : 'primary'" :loading="busy" @click="next">
            {{ nextLabel }}
          </StellaButton>
          <StellaButton v-else variant="primary" :loading="busy" @click="finish">完成</StellaButton>
        </template>
      </StellaGlassCard>
    </template>

    <StellaModal :visible="Boolean(finished)" :title="systemStore.setupRequired ? '正在启用角色' : '新建完成'" width="440px" :loading="rolesStore.activationPhase === 'running'" @update:visible="value => !value && !systemStore.setupRequired && goLibrary()">
      <StellaSpinner v-if="systemStore.setupRequired && rolesStore.activationPhase === 'running'" show-label :label="rolesStore.activationJob?.stage_label || '正在启用角色'" />
      <StellaInlineError v-else-if="systemStore.setupRequired && rolesStore.activationPhase === 'failed'" :error="rolesStore.activationError" :retry="activateFinished" />
      <StellaAlert v-else-if="finished" type="success" :title="`${finished.name}已加入角色库。`" :description="systemStore.setupRequired ? '角色已启用，可以开始使用。' : '她还没有启用。'" />
      <template #footer>
        <template v-if="systemStore.setupRequired">
          <StellaButton v-if="rolesStore.activationPhase === 'failed'" variant="primary" @click="activateFinished">重试启用</StellaButton>
          <StellaButton v-else-if="rolesStore.activationPhase === 'succeeded'" variant="primary" @click="finishSetup">进入 Stella</StellaButton>
        </template>
        <template v-else>
          <StellaButton @click="goLibrary">去角色库</StellaButton>
          <StellaButton variant="primary" @click="activateNow">立即启用</StellaButton>
        </template>
      </template>
    </StellaModal>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import { ArrowLeft } from '@element-plus/icons-vue'
import {
  StellaAlert,
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaModal,
  StellaSkeleton,
  StellaSteps,
  feedback,
  type StellaStep
} from '@/components/ui'
import NotebookChapterPaper from '@/components/studio/notebook/NotebookChapterPaper.vue'
import { useNotebook } from '@/components/studio/notebook/useNotebook'
import WizardBasics from '@/components/studio/WizardBasics.vue'
import WizardConfirm from '@/components/studio/WizardConfirm.vue'
import StickerLibrary from '@/components/stickers/StickerLibrary.vue'
import StyleReferenceUpload from '@/components/stickers/drawing/StyleReferenceUpload.vue'
import type { ChapterId } from '@/api/notebook'
import { requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type DocIssue, type RoleDetail } from '@/api/roleStudio'
import { rolesService, type RegistryRole } from '@/api/roles'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'
import { useRoleContextStore } from '@/stores/roleContext'

/**
 * 新建角色向导 `/roles/new`（规划 §5.6，契约 N3；F-V4 改为笔记本章节，审计 §5.1）。
 * 第 1 步就在后端创建草稿；第 2 步按服务端下发的七章一章一章写，翻章时自动保存笔记；
 * 「完成」= 保存笔记 → 应用到角色 → 草稿转正式。必填的只有「她是谁」和头像。
 * 章节标题要等草稿建好、读到 chapter_definitions 才有，所以七章合成一步，不在步骤条里各占一格。
 * 地址带 ?draft=&step=&chapter= 可以续上。
 */
const STEP_TITLES = ['基本信息', '写笔记', '表情包（可选）', '形象与确认']
/** v1.1.3 §2.2 第 12 条：向导四步，表情包是第 3 步，可以跳过；原来的最后一步不拆 */
const STICKER_STEP = 2
const CONFIRM_STEP = 3

const route = useRoute()
const router = useRouter()
const rolesStore = useRolesStore()
const systemStore = useSystemStore()
const roleContextStore = useRoleContextStore()

const draft = ref<RoleDetail | null>(null)
const step = ref(0)
const chapterIndex = ref(0)
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const busy = ref(false)
const finalizeIssues = ref<DocIssue[]>([])
const finished = ref<RegistryRole | null>(null)
const basics = ref<InstanceType<typeof WizardBasics> | null>(null)
/** 第 3 步表情库的总数：为 0 时给「这一步先跳过」 */
const stickerCount = ref(0)

const nb = useNotebook(() => draft.value?.role_id ?? '')

const chapter = computed(() => nb.definitions.value[chapterIndex.value])
const lastChapter = computed(() => Math.max(0, nb.definitions.value.length - 1))
const avatarMissing = computed(() => nb.issues.value.some(item => item.code === 'AVATAR_REQUIRED'))
const issueChapters = computed(() => {
  const ids = [...new Set(nb.issues.value.filter(item => item.code !== 'AVATAR_REQUIRED').map(item => item.chapter_id))]
  return ids.flatMap(id => nb.definitions.value.filter(item => item.id === id))
})

const STEPS = computed<StellaStep[]>(() =>
  STEP_TITLES.map((title, index) => {
    const failed = (index === CONFIRM_STEP && (finalizeIssues.value.length > 0 || avatarMissing.value)) || (index === 1 && issueChapters.value.length > 0)
    return { title, ...(failed ? { status: 'error' as const } : {}) }
  })
)

const nextLabel = computed(() => {
  if (step.value === 0) return draft.value ? '下一步' : '创建草稿并继续'
  if (step.value === 1 && chapterIndex.value < lastChapter.value) return '下一章'
  return '下一步'
})

function syncQuery() {
  const query: Record<string, string> = draft.value ? { draft: draft.value.role_id, step: String(step.value + 1) } : {}
  if (draft.value && step.value === 1) query.chapter = String(chapterIndex.value + 1)
  router.replace({ query })
}

async function loadDraft() {
  const roleId = typeof route.query.draft === 'string' ? route.query.draft : ''
  if (!roleId) return
  loading.value = true
  loadError.value = null
  try {
    draft.value = await roleStudioService.getRole(roleId)
    const requested = Number(route.query.step) - 1
    step.value = Number.isInteger(requested) && requested >= 0 && requested < STEP_TITLES.length ? requested : 1
    const chapterRequested = Number(route.query.chapter) - 1
    chapterIndex.value = Number.isInteger(chapterRequested) && chapterRequested >= 0 && chapterRequested < 7 ? chapterRequested : 0
  } catch (failure) {
    loadError.value = requestFailure(failure)
  } finally {
    loading.value = false
  }
}

/** 离开当前章或当前步之前保存笔记；保存失败就停在原地，内容不丢 */
async function saveNotebook(): Promise<boolean> {
  if (!draft.value || !nb.view.value) return true
  return nb.save()
}

async function goTo(target: number) {
  if (target === step.value || busy.value) return
  if (target > 0 && !draft.value) return
  busy.value = true
  try {
    if (!(await saveNotebook())) return
    step.value = target
    syncQuery()
  } finally {
    busy.value = false
  }
}

function openChapter(id: ChapterId) {
  const index = nb.definitions.value.findIndex(item => item.id === id)
  if (index < 0) return
  chapterIndex.value = index
  step.value = 1
  syncQuery()
}

async function next() {
  busy.value = true
  try {
    if (step.value === 0) {
      const created = await basics.value?.submit()
      if (!created) return
      // 注册表也要刷新：角色库里出现「草稿」卡片，形象步骤的素材读取也要用到
      // v1.1：草稿建好后进生成链（V1.1-PLAN §4.1「生成链负责新建角色」）；笔记本手写仍可从生成链页回到这里
      await rolesStore.load()
      router.push(`/roles/${created.role_id}/generate`)
      return
    }
    if (!(await saveNotebook())) return
    if (step.value === 1 && chapterIndex.value === 0 && !nb.draft.value.identity.trim()) {
      feedback.warning('先写「她是谁」，这是唯一必填的一章')
      return
    }
    if (step.value === 1 && chapterIndex.value < lastChapter.value) chapterIndex.value += 1
    else step.value += 1
    syncQuery()
  } finally {
    busy.value = false
  }
}

async function back() {
  busy.value = true
  try {
    if (!(await saveNotebook())) return
    if (step.value === 1 && chapterIndex.value > 0) chapterIndex.value -= 1
    else {
      step.value -= 1
      if (step.value === 1) chapterIndex.value = lastChapter.value
    }
    syncQuery()
  } finally {
    busy.value = false
  }
}

async function skipToConfirm() {
  busy.value = true
  try {
    if (!(await saveNotebook())) return
    step.value = STICKER_STEP
    syncQuery()
  } finally {
    busy.value = false
  }
}

/** 完成：保存笔记 → 应用到角色（转换出人设、说话方式和世界设定）→ 草稿转正式（未启用） */
async function finish() {
  if (!draft.value) return
  if (!nb.draft.value.identity.trim()) {
    feedback.warning('先写「她是谁」')
    openChapter('identity')
    return
  }
  busy.value = true
  finalizeIssues.value = []
  try {
    const applied = await nb.apply()
    if (!applied) return
    finished.value = await roleStudioService.finalize(draft.value.role_id)
    await rolesStore.load()
    if (systemStore.setupRequired) void activateFinished()
  } catch (failure) {
    const normalized = requestFailure(failure)
    const issues = normalized.details?.issues as DocIssue[] | undefined
    if (issues?.length) {
      finalizeIssues.value = issues
      feedback.warning('还有没完成的项，按下面列出的补齐')
    } else {
      feedback.error(normalized.message)
    }
  } finally {
    busy.value = false
  }
}

async function discard() {
  if (!draft.value) return
  const confirmed = await feedback.confirm({
    title: `删除草稿「${draft.value.name}」`,
    message: '草稿还没有启用过，没有任何记忆或联系人。删除后角色 ID 可以重新使用。',
    confirmText: '删除草稿',
    danger: true
  })
  if (!confirmed) return
  busy.value = true
  try {
    // 契约 §8：删除草稿忽略 data_policy，不留 retained
    await rolesService.deleteRole(draft.value.role_id)
    rolesStore.forgetAssets(draft.value.role_id)
    await rolesStore.load()
    draft.value = null
    feedback.success('草稿已删除')
    router.push('/roles')
  } catch (failure) {
    feedback.error(`删除失败：${requestFailure(failure).message}`)
  } finally {
    busy.value = false
  }
}

function goLibrary() {
  finished.value = null
  router.push('/roles')
}

function activateNow() {
  const roleId = finished.value?.role_id
  finished.value = null
  router.push('/roles')
  if (roleId) rolesStore.requestSwitch(roleId)
}

async function activateFinished() {
  if (!finished.value) return
  await rolesStore.activate(finished.value.role_id)
  if (rolesStore.activationPhase === 'succeeded') await finishSetup()
}

async function finishSetup() {
  await systemStore.fetchState()
  const roleId = rolesStore.activeRoleId
  if (roleId) roleContextStore.setContext({ role_id: roleId })
  await router.replace('/')
}

/** 草稿确定后读取它的笔记（章节定义也从这里来） */
watch(() => draft.value?.role_id, roleId => {
  if (roleId) void nb.load()
})

/** 从角色库「继续编辑」进来，或在本页切换了草稿 */
watch(
  () => route.query.draft,
  value => {
    if (typeof value === 'string' && value !== draft.value?.role_id) loadDraft()
  }
)

/** 离开前先试着保存笔记；保存不了再问 */
onBeforeRouteLeave(async () => {
  if (!draft.value || !nb.dirty.value) return true
  if (await nb.save()) return true
  return feedback.confirm({
    title: '笔记没能保存',
    message: '离开会丢掉这一章还没保存的改动。',
    confirmText: '离开',
    danger: true
  })
})

function beforeUnload(event: BeforeUnloadEvent) {
  if (nb.dirty.value) event.preventDefault()
}

onMounted(() => {
  rolesStore.ensureLoaded()
  loadDraft()
  window.addEventListener('beforeunload', beforeUnload)
})

onBeforeUnmount(() => {
  nb.stopWaiting()
  window.removeEventListener('beforeunload', beforeUnload)
})
</script>

<style scoped>
.role-wizard {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.role-wizard__back {
  align-self: flex-start;
}

.role-wizard__head {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.role-wizard__saved {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.role-wizard__progress {
  display: flex;
  justify-content: space-between;
  gap: var(--spacing-md);
  margin-bottom: var(--spacing-lg);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.role-wizard__avatar-issue {
  margin: 0 0 var(--spacing-md);
  font-size: var(--font-size-body);
  color: var(--color-error);
}

.role-wizard__spacer {
  flex: 1;
}
</style>
