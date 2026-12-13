<template>
  <div class="doc-editor" :class="{ 'has-ai': Boolean(ai) }">
    <div class="doc-editor__main">
      <StellaSkeleton v-if="loading && !loaded" :rows="6" />
      <StellaInlineError v-else-if="loadError" :error="loadError" :retry="load" />
      <template v-else>
        <StellaCodeEditor
          ref="editor"
          v-model="content"
          :language="language"
          :markers="markers"
          :height="height"
          :aria-label="label"
        />

        <div class="doc-editor__toolbar">
          <span class="doc-editor__status" :class="{ 'is-dirty': dirty }">{{ statusText }}</span>
          <slot name="actions" />
          <StellaButton :loading="validating" :disabled="saving" @click="runValidate">校验</StellaButton>
          <StellaButton variant="primary" :loading="saving" :disabled="!dirty || validating" @click="save">保存</StellaButton>
        </div>

        <StellaAlert v-if="validatedOk" type="success" title="校验通过" closable @close="validatedOk = false" />
        <StudioIssueList :issues="issues" @reveal="reveal" />
        <StellaInlineError v-if="saveError" :error="saveError" />
      </template>
    </div>

    <StellaCollapse v-if="ai && loaded" v-model="aiOpen" :items="AI_ITEMS" class="doc-editor__ai">
      <template #ai>
        <AiAssistPanel
          :target="ai.target"
          :role-name="ai.roleName"
          :role-id="roleId"
          :default-brief="ai.brief"
          :existing-text="content"
          @replace="text => editor?.replaceAll(text)"
          @insert="text => editor?.insertAtCursor(text)"
        />
      </template>
    </StellaCollapse>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaCodeEditor,
  StellaCollapse,
  StellaInlineError,
  StellaSkeleton,
  feedback,
  type StellaEditorMarker
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import {
  roleStudioService,
  type AiTargetField,
  type DocIssue,
  type SaveOutcome,
  type ValidationResult
} from '@/api/roleStudio'
import { formatProjectDateTime } from '@/utils/time'
import AiAssistPanel from './AiAssistPanel.vue'
import StudioIssueList from './StudioIssueList.vue'

/**
 * 一份可编辑文档的完整流程（规划 §5.4「保存流程」），人设、说话方式、世界文件、向导各步共用：
 * 读取 → 编辑 → 保存前先 validate（错误定位到行）→ update → 按后端返回的 applied / requires_restart 提示。
 * 人设与说话方式带版本，409 时让用户决定是否重新加载；世界文件没有版本字段（契约如此），不会有 409。
 */
const props = withDefaults(
  defineProps<{
    roleId: string
    /** persona / speaking-style 走带版本的接口；world 需要同时给 file */
    kind: 'persona' | 'speaking-style' | 'world'
    file?: string
    language: 'yaml' | 'plaintext'
    label: string
    /** 角色当前的状态，只用来决定保存成功后怎么说「什么时候生效」 */
    roleStatus: 'active' | 'draft' | 'other'
    ai?: { target: AiTargetField; roleName: string; brief?: string }
    height?: string
  }>(),
  { file: undefined, ai: undefined, height: '420px' }
)

const emit = defineEmits<{ saved: [outcome: SaveOutcome]; 'update:dirty': [value: boolean] }>()

const AI_ITEMS = [{ name: 'ai', title: 'AI 辅助', description: '生成候选，由你决定要不要用' }]

const editor = ref<InstanceType<typeof StellaCodeEditor> | null>(null)
const content = ref('')
const savedContent = ref('')
const version = ref('')
const lastModified = ref<string | null>(null)
const loading = ref(false)
const loaded = ref(false)
const loadError = ref<RequestFailure | null>(null)
const validating = ref(false)
const saving = ref(false)
const validatedOk = ref(false)
const issues = ref<DocIssue[]>([])
const saveError = ref<RequestFailure | null>(null)
const aiOpen = ref<string[]>([])

const dirty = computed(() => loaded.value && content.value !== savedContent.value)

const markers = computed<StellaEditorMarker[]>(() =>
  issues.value
    .filter((issue): issue is DocIssue & { line: number } => issue.line !== null)
    .map(issue => ({ line: issue.line, column: issue.column, severity: issue.severity, message: issue.message }))
)

const statusText = computed(() => {
  if (dirty.value) return '有未保存的修改'
  if (!lastModified.value) return '还没有保存过'
  const date = new Date(lastModified.value)
  if (Number.isNaN(date.getTime())) return '已保存'
  return `已保存 · ${formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })}`
})

watch(dirty, value => emit('update:dirty', value))
// 内容一改，上一次的校验结论就不再成立
watch(content, () => { validatedOk.value = false })

function worldFile() {
  if (!props.file) throw new Error('DocEditor: kind="world" requires a file name')
  return props.file
}

async function load() {
  loading.value = true
  loadError.value = null
  try {
    if (props.kind === 'world') {
      const doc = await roleStudioService.getWorldFile(props.roleId, worldFile())
      content.value = savedContent.value = doc.content
      lastModified.value = doc.last_modified
    } else {
      const doc = await roleStudioService.getDoc(props.roleId, props.kind)
      content.value = savedContent.value = doc.content
      version.value = doc.version
      lastModified.value = doc.last_modified
    }
    issues.value = []
    saveError.value = null
    validatedOk.value = false
    loaded.value = true
  } catch (failure) {
    loadError.value = requestFailure(failure)
  } finally {
    loading.value = false
  }
}

function validateRequest(): Promise<ValidationResult> {
  return props.kind === 'world'
    ? roleStudioService.validateWorldFile(props.roleId, worldFile(), content.value)
    : roleStudioService.validateDoc(props.roleId, props.kind, content.value, version.value)
}

/** 文件在别处被改过（规划 §5.4 第 4 步）：由用户决定是否丢掉自己的改动重新加载 */
async function conflict() {
  const reload = await feedback.confirm({
    title: '文件在别处被修改过',
    message: '重新加载会丢掉你未保存的改动。',
    confirmText: '重新加载',
    danger: true
  })
  if (reload) await load()
}

/** 返回是否通过；出错（含 409）时返回 false 并已经给出提示 */
async function validate(): Promise<boolean> {
  saveError.value = null
  try {
    const result = await validateRequest()
    issues.value = [...result.errors, ...result.warnings]
    return result.valid
  } catch (failure) {
    const normalized = requestFailure(failure)
    if (normalized.status === 409) await conflict()
    else saveError.value = normalized
    return false
  }
}

async function runValidate() {
  validating.value = true
  validatedOk.value = false
  try {
    validatedOk.value = await validate()
  } finally {
    validating.value = false
  }
}

function announce(outcome: SaveOutcome) {
  if (outcome.unchanged) return feedback.info('内容没有变化')
  if (outcome.applied) return feedback.success('已保存并生效')
  if (props.roleStatus === 'draft') return feedback.success('已保存到草稿')
  // 重启服务不会重新读取角色文件（N2 契约 §5），要重新加载这个角色才生效
  if (props.roleStatus === 'active') return feedback.success('已保存，重新加载角色后生效')
  return feedback.success('已保存，下次启用时生效')
}

async function save(): Promise<boolean> {
  if (saving.value) return false
  saving.value = true
  validatedOk.value = false
  try {
    if (!(await validate())) {
      if (issues.value.length) feedback.warning('校验没有通过，按下面列出的问题修改后再保存')
      return false
    }
    const result = props.kind === 'world'
      ? await roleStudioService.updateWorldFile(props.roleId, worldFile(), content.value)
      : await roleStudioService.updateDoc(props.roleId, props.kind, content.value, version.value)
    savedContent.value = content.value
    lastModified.value = result.last_modified ?? lastModified.value
    if ('version' in result && typeof result.version === 'string' && result.version) version.value = result.version
    issues.value = []
    announce(result)
    emit('saved', result)
    return true
  } catch (failure) {
    const normalized = requestFailure(failure)
    const rejected = normalized.details?.issues as DocIssue[] | undefined
    if (normalized.status === 409) await conflict()
    else if (rejected?.length) issues.value = rejected
    else saveError.value = normalized
    return false
  } finally {
    saving.value = false
  }
}

function reveal(issue: DocIssue) {
  if (issue.line !== null) editor.value?.revealLine(issue.line, issue.column ?? 1)
}

onMounted(load)

defineExpose({ save, validate, load, dirty, content })
</script>

<style scoped>
.doc-editor {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--spacing-lg);
  align-items: start;
}

.doc-editor.has-ai {
  grid-template-columns: minmax(0, 1fr) 360px;
}

.doc-editor__main {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-width: 0;
}

.doc-editor__toolbar {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.doc-editor__status {
  flex: 1;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.doc-editor__status.is-dirty {
  color: var(--color-warning);
}
</style>
