<template>
  <div class="nb">
    <StellaSkeleton v-if="nb.loading.value && !nb.view.value" :rows="8" />
    <StellaInlineError v-else-if="nb.loadError.value && !nb.view.value" :error="nb.loadError.value" :retry="() => nb.load()" />

    <template v-else-if="nb.view.value">
      <!-- 顶部状态与两个动作：保存只存笔记；应用到角色才转换运行文件（用户裁决） -->
      <div class="nb__bar">
        <p class="nb__status" :class="`is-${status.tone}`">{{ status.text }}</p>
        <StellaButton :loading="nb.saving.value && !nb.applying.value" :disabled="!nb.dirty.value || busy" @click="save">保存笔记</StellaButton>
        <StellaTooltip :content="applyBlocker" :disabled="!applyBlocker">
          <span class="nb__gated" :tabindex="applyBlocker ? 0 : undefined">
            <StellaButton variant="primary" :loading="nb.applying.value" :disabled="Boolean(applyBlocker)" @click="apply">
              {{ nb.applying.value ? '正在应用…' : '应用到角色' }}
            </StellaButton>
          </span>
        </StellaTooltip>
      </div>

      <!--
        旧角色没有笔记：GET 不会自动花钱整理，由用户决定。
        但已有角色手写「她是谁」会被当作改写人设；人设文件分不出章节时应用会被拒（SOURCE_SECTION_UNMAPPABLE），
        而「她是谁」又是应用的必填项，所以把整理作为首选入口，并把原因说清楚。
      -->
      <StellaAlert
        v-if="!nb.view.value.exists && roleStatus !== 'draft'"
        type="info"
        title="先让 AI 从现有设定整理一版"
        description="这个角色已经有自己的设定。先整理一版并确认，之后只改你想改的章，其余设定原样保留；直接手写「她是谁」，应用时可能因为原人设没法按章节改写而被拒绝。整理只生成建议，采纳后才保存。"
      >
        <template #actions>
          <StellaButton size="sm" :loading="nb.reversing.value && !nb.reverseCandidate.value" :disabled="busy" @click="nb.startReverse">
            让 AI 整理一版
          </StellaButton>
        </template>
      </StellaAlert>

      <StellaAlert
        v-if="nb.view.value.out_of_sync || nb.applyError.value?.code === 'NOTEBOOK_SOURCE_CHANGED'"
        type="warning"
        title="高级设定改过了，笔记和角色文件对不上"
        description="为了不用旧笔记覆盖新的设定，现在不能应用。让 AI 从现有设定重新整理并确认，或继续在「高级」里编辑。"
      >
        <template #actions>
          <StellaButton size="sm" :loading="nb.reversing.value && !nb.reverseCandidate.value" :disabled="busy" @click="nb.startReverse">
            重新整理
          </StellaButton>
          <StellaButton size="sm" variant="assist" @click="emit('open-advanced')">去高级编辑</StellaButton>
        </template>
      </StellaAlert>

      <StellaAlert v-if="nb.reverseError.value && !nb.reverseCandidate.value" type="error" :title="nb.reverseError.value.message" :description="nb.reverseError.value.hint" />

      <StellaAlert
        v-if="nb.saveError.value?.code === 'NOTEBOOK_VERSION_CONFLICT'"
        type="warning"
        title="笔记已经在别的窗口改过了"
        description="你在这里写的内容还在。重新读取后，你改过的章保留你的版本，其余章换成最新的。"
      >
        <template #actions>
          <StellaButton size="sm" :loading="nb.loading.value" @click="nb.load({ keepLocal: true })">重新读取并保留我的修改</StellaButton>
        </template>
      </StellaAlert>
      <StellaInlineError v-else-if="nb.saveError.value && nb.saveError.value.code !== 'NOTEBOOK_SOURCE_CHANGED'" :error="nb.saveError.value" />

      <StellaAlert v-if="nb.applyWaiting.value" type="info" title="正在转换为角色设定" description="转换需要一点时间，完成后会告诉你哪些章节被改写了。" />

      <StellaAlert v-if="nb.issues.value.length" type="error" title="应用没有完成，角色设定没有改动" :description="issueSummary">
        <template v-if="firstIssueChapter" #actions>
          <StellaButton size="sm" @click="current = firstIssueChapter!">看第一处问题</StellaButton>
        </template>
      </StellaAlert>
      <StellaInlineError
        v-else-if="nb.applyError.value && nb.applyError.value.code !== 'NOTEBOOK_SOURCE_CHANGED'"
        :error="nb.applyError.value"
        :retry="apply"
      />

      <StellaAlert v-if="applied" :type="applied.type" :title="applied.title" :description="applied.description">
        <template v-if="applied.reload" #actions>
          <StellaButton size="sm" @click="rolesStore.requestSwitch(roleId)">重新加载角色</StellaButton>
        </template>
      </StellaAlert>

      <div class="nb__body">
        <nav class="nb__toc" aria-label="章节">
          <a
            v-for="definition in nb.definitions.value"
            :key="definition.id"
            :href="`#nb-${definition.id}`"
            class="nb__toc-item"
            :class="{ 'is-active': current === definition.id }"
            :aria-current="current === definition.id ? 'true' : undefined"
            @click.prevent="current = definition.id"
          >
            <span class="nb__toc-title">{{ definition.title }}</span>
            <span v-if="(nb.issuesByChapter.value.get(definition.id) ?? []).length" class="nb__toc-mark is-error" aria-label="有问题">!</span>
            <span v-else-if="nb.dirtyChapters.value.includes(definition.id)" class="nb__toc-mark is-dirty" aria-label="未保存" />
            <span v-else-if="!nb.draft.value[definition.id].trim()" class="nb__toc-empty">{{ definition.required ? '必填' : '空' }}</span>
          </a>
        </nav>

        <StellaGlassCard v-if="currentDefinition" padding="lg" class="nb__paper">
          <NotebookChapterPaper
            :key="currentDefinition.id"
            v-model="nb.draft.value[currentDefinition.id]"
            :role-id="roleId"
            :definition="currentDefinition"
            :versions="nb.versions.value"
            :issues="nb.issuesByChapter.value.get(currentDefinition.id) ?? []"
            :dirty="nb.dirtyChapters.value.includes(currentDefinition.id)"
            :disabled="nb.applying.value"
            @open-advanced="emit('open-advanced')"
            @open-assets="emit('open-assets')"
          />
          <p v-if="packageIssues.length" class="nb__package-issues">{{ packageIssues.map(item => item.message).join('；') }}</p>
        </StellaGlassCard>
      </div>
    </template>

    <NotebookReverseReview
      :candidate="nb.reverseCandidate.value"
      :definitions="nb.definitions.value"
      :busy="nb.reversing.value"
      :error="nb.reverseError.value"
      @accept="acceptReverse"
      @discard="nb.discardReverse"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton,
  StellaTooltip,
  feedback,
  type StellaStatus
} from '@/components/ui'
import type { ChapterId, NotebookChapters } from '@/api/notebook'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'
import { formatProjectDateTime } from '@/utils/time'
import NotebookChapterPaper from './NotebookChapterPaper.vue'
import NotebookReverseReview from './NotebookReverseReview.vue'
import { useNotebook } from './useNotebook'

/** 角色工坊的笔记本（F-V4，审计 §5.1，契约 V1-B4 第二稿）：左边章节目录，右边一张纸 */
const props = defineProps<{ roleId: string; roleStatus: 'active' | 'draft' | 'other' }>()
const emit = defineEmits<{ 'open-advanced': []; 'open-assets': []; applied: []; 'update:dirty': [value: boolean] }>()

const rolesStore = useRolesStore()
const systemStore = useSystemStore()
const nb = useNotebook(() => props.roleId)
const current = ref<ChapterId>('identity')

const currentDefinition = computed(() => nb.definitions.value.find(item => item.id === current.value))
const busy = computed(() => nb.applying.value || nb.saving.value || nb.reversing.value)

const applyBlocker = computed(() => {
  const view = nb.view.value
  if (!view) return '笔记还没读取完'
  if (view.out_of_sync) return '高级设定改过了，先重新整理或继续用高级编辑'
  if (!nb.draft.value.identity.trim()) return '先写「她是谁」'
  if (busy.value && !nb.applying.value) return '正在保存'
  return ''
})

const status = computed<{ text: string; tone: 'muted' | 'warn' | 'ok' }>(() => {
  const view = nb.view.value
  if (!view) return { text: '', tone: 'muted' }
  if (nb.dirty.value) return { text: `有 ${nb.dirtyChapters.value.length} 章修改还没保存`, tone: 'warn' }
  if (!view.exists) return { text: '还没有笔记', tone: 'muted' }
  if (view.unapplied_changes) return { text: '已保存，还没应用到角色', tone: 'warn' }
  const at = view.last_application?.applied_at
  if (at) {
    const date = new Date(at)
    const when = Number.isNaN(date.getTime()) ? '' : formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
    return { text: `已保存，已应用到角色${when ? `（${when}）` : ''}`, tone: 'ok' }
  }
  return { text: '已保存', tone: 'ok' }
})

const titleOf = (id: ChapterId) => nb.definitions.value.find(item => item.id === id)?.title ?? id
const firstIssueChapter = computed(() => nb.issues.value.find(item => item.chapter_id)?.chapter_id ?? null)
const packageIssues = computed(() => nb.issuesByChapter.value.get(null) ?? [])
const issueSummary = computed(() => {
  const chapters = [...new Set(nb.issues.value.map(item => item.chapter_id).filter((id): id is ChapterId => Boolean(id)))]
  const parts = chapters.length ? [`要补齐的章节：${chapters.map(titleOf).join('、')}`] : []
  if (packageIssues.value.length) parts.push(packageIssues.value.map(item => item.message).join('；'))
  return `${parts.join('。')}。目录里标「!」的章节旁有具体说明。`
})

/** 应用结果：按 converted / preserved 说清哪些章真的改写了（契约 §4） */
const applied = computed<{ type: StellaStatus; title: string; description: string; reload: boolean } | null>(() => {
  const result = nb.applyResult.value
  if (!result) return null
  if (result.unchanged) {
    return { type: 'info', title: '没有需要转换的修改', description: '笔记和角色设定已经一致，这次没有改动任何文件。', reload: false }
  }
  const converted = result.converted_chapters.map(titleOf).join('、')
  const preserved = result.preserved_chapters.map(titleOf).join('、')
  const defaults = result.defaults_used.length ? `「${result.defaults_used.map(titleOf).join('、')}」还没写，先用了中性的默认设定。` : ''
  const when = result.requires_restart
    ? '重新加载角色后生效。'
    : props.roleStatus === 'draft' ? '完成新建并启用后生效。' : '下次启用这个角色时生效。'
  return {
    type: 'success',
    title: '已转换为角色设定',
    description: `改写了：${converted}。${preserved ? `保留原设定：${preserved}。` : ''}${defaults}${when}`,
    reload: result.requires_restart && props.roleStatus === 'active'
  }
})

async function save() {
  if (await nb.save()) feedback.success('笔记已保存')
}

async function apply() {
  const result = await nb.apply()
  if (result) {
    emit('applied')
    void systemStore.fetchState()
    void rolesStore.load()
  }
}

async function acceptReverse(chapters: NotebookChapters) {
  if (await nb.acceptReverse(chapters)) feedback.success('已采纳并保存笔记')
}

watch(nb.dirty, value => emit('update:dirty', value))
watch(() => props.roleId, () => {
  current.value = 'identity'
  void nb.load()
})

onMounted(() => nb.load())
onBeforeUnmount(() => nb.stopWaiting())

/** 高级编辑保存后笔记可能 out_of_sync，由父页面通知重读 */
defineExpose({ reload: () => nb.load({ keepLocal: true }), dirty: nb.dirty })
</script>

<style scoped>
.nb {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.nb__bar {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

.nb__bar :deep(.el-button + .el-button) {
  margin-left: 0;
}

.nb__status {
  margin: 0 auto 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.nb__status.is-warn {
  color: var(--color-warning);
}

.nb__status.is-ok {
  color: var(--color-success);
}

.nb__gated {
  display: inline-flex;
}

.nb__body {
  display: grid;
  grid-template-columns: 200px minmax(0, 1fr);
  gap: var(--spacing-xl);
  align-items: start;
}

.nb__toc {
  position: sticky;
  top: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.nb__toc-item {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-sm) var(--spacing-md);
  border-radius: var(--radius-md);
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  text-decoration: none;
  transition: background-color var(--transition-normal) var(--easing-ease-out);
}

.nb__toc-item:hover {
  background: var(--color-bg-hover);
  color: var(--color-text-primary);
  text-decoration: none;
}

.nb__toc-item:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.nb__toc-item.is-active {
  background: var(--color-primary-tint);
  color: var(--color-primary-pressed);
  font-weight: var(--font-weight-semibold);
}

.nb__toc-title {
  flex: 1;
  min-width: 0;
}

.nb__toc-mark {
  flex-shrink: 0;
}

.nb__toc-mark.is-error {
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-bold);
  color: var(--color-error);
}

.nb__toc-mark.is-dirty {
  width: 8px;
  height: 8px;
  border-radius: var(--radius-full);
  background: var(--color-warning);
}

.nb__toc-empty {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.nb__package-issues {
  margin: var(--spacing-md) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}
</style>
