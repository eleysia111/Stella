<template>
  <section class="nb-ai" aria-label="AI 帮我写">
    <div class="nb-ai__head">
      <h4 class="nb-ai__title">AI 帮我写</h4>
      <StellaSegmented v-model="modeValue" :options="modeOptions" size="sm" ariaLabel="AI 帮我写的方式" :disabled="running" />
    </div>
    <p class="nb-ai__hint">{{ MODE_HINT[mode] }}</p>

    <!-- 回答引导问题：每题一个输入框，只把回答组织成正文，不补造没回答的 -->
    <div v-if="mode === 'answer_questions'" class="nb-ai__answers">
      <label v-for="question in definition.questions" :key="question.id" class="nb-ai__answer">
        <span class="nb-ai__question">{{ question.text }}</span>
        <StellaInput
          v-model="answers[question.id]"
          :aria-label="question.text"
          placeholder="可以只回答其中几题"
          :maxlength="ANSWER_MAX"
          :disabled="running"
        />
      </label>
    </div>

    <p v-if="mode === 'fix_issues'" class="nb-ai__fix">
      要补齐：{{ issueCodes.map(code => issueLabel(code)).join('、') }}
    </p>

    <StellaInput
      v-if="mode !== 'fix_issues'"
      v-model="instruction"
      aria-label="补充要求"
      placeholder="补充要求（可选），例如：语气再温柔一点"
      :maxlength="AI_INSTRUCTION_MAX"
      :disabled="running"
    />

    <div class="nb-ai__actions">
      <StellaButton v-if="running" size="sm" @click="stop">停止</StellaButton>
      <StellaTooltip v-else :content="blocker" :disabled="!blocker">
        <span class="nb-ai__gated" :tabindex="blocker ? 0 : undefined">
          <StellaButton size="sm" :disabled="Boolean(blocker) || disabled" @click="generate()">
            {{ candidate || partial ? '重新生成' : '生成建议' }}
          </StellaButton>
        </span>
      </StellaTooltip>
    </div>

    <StellaAlert v-if="error?.code === 'NO_ACTIVE_PROVIDER'" type="warning" title="还没有可用的模型" description="先在供应商页配置并测试，笔记本身不用模型也能保存。">
      <template #actions>
        <RouteButton to="/providers" size="sm" unavailable-text="供应商中心还没有开放">去配置</RouteButton>
      </template>
    </StellaAlert>
    <StellaAlert
      v-else-if="error?.code === 'NOTEBOOK_VERSION_CONFLICT' || error?.code === 'NOTEBOOK_SOURCE_CHANGED'"
      type="warning"
      :title="error.message"
      description="这次没有生成建议，你写的内容没有改动。先处理页面上方的提示再试。"
    />
    <StellaInlineError v-else-if="error" :error="error" :retry="() => generate()" />

    <!-- 候选只做预览：生成中的片段未经校验，done 之后才能采纳；采纳只是替换正文，还要保存再应用 -->
    <div v-if="running || candidate || partial" class="nb-ai__preview" :class="{ 'is-streaming': running }" aria-live="polite">
      <p class="nb-ai__preview-label">
        <StellaSpinner v-if="running" size="sm" />
        {{ running ? '正在生成建议…' : candidate ? 'AI 建议 · 可以采纳或丢弃' : '生成没有完成，这段不能采纳' }}
      </p>
      <p class="nb-ai__preview-text">{{ candidate?.candidate_text ?? partial }}</p>
      <div v-if="candidate && !running" class="nb-ai__preview-actions">
        <StellaButton size="sm" @click="accept">采纳</StellaButton>
        <StellaButton size="sm" variant="ghost" @click="discard">丢弃</StellaButton>
        <span class="nb-ai__preview-note">采纳后替换本章正文，记得保存。</span>
      </div>
      <div v-else-if="!running" class="nb-ai__preview-actions">
        <StellaButton size="sm" variant="ghost" @click="discard">清除</StellaButton>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaInlineError,
  StellaInput,
  StellaSegmented,
  StellaSpinner,
  StellaTooltip,
  type StellaOption,
  type StellaOptionValue
} from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import { AI_INSTRUCTION_MAX } from '@/api/roleStudio'
import {
  ANSWER_MAX,
  notebookService,
  type ChapterDefinition,
  type NotebookAiCandidate,
  type NotebookAiMode,
  type NotebookVersions
} from '@/api/notebook'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { useRolesStore } from '@/stores/roles'
import { issueLabel } from './issues'

/**
 * 一章的「AI 帮我写」（契约 §4 四种 mode）。提示词由服务端按 mode 选择，前端只传模式和素材。
 * existing_text 用编辑框里还没保存的正文；其他章的上下文由服务端读已保存的笔记。
 */
const props = defineProps<{
  roleId: string
  definition: ChapterDefinition
  text: string
  versions: NotebookVersions | null
  /** 本章可以交给 AI 补齐的问题码（已按 allowed_issue_codes 过滤） */
  issueCodes: string[]
  disabled?: boolean
}>()
const emit = defineEmits<{ accept: [text: string] }>()

// ai-complete 要求 role_name；注册表里读不到名字（例如刚建的草稿还没刷新）时退回角色 ID
const rolesStore = useRolesStore()
const roleName = computed(() => rolesStore.byId.get(props.roleId)?.name?.trim() || props.roleId)

const MODE_HINT: Record<NotebookAiMode, string> = {
  polish: '只润色现在这段文字，不增加、不改变事实。',
  expand: '按已有内容和引导问题扩写；新细节只是建议，采纳前请核对。',
  answer_questions: '回答下面的问题，AI 把回答整理成正文，不会补造没回答的内容。',
  fix_issues: '只针对应用时发现的问题补齐本章；补上的时间、地点请核对后再采纳。'
}

const mode = ref<NotebookAiMode>('expand')
const instruction = ref('')
const answers = reactive<Record<string, string>>({})
const running = ref(false)
const partial = ref('')
const candidate = ref<NotebookAiCandidate | null>(null)
const error = ref<RequestFailure | null>(null)
let controller: AbortController | null = null

const modeOptions = computed<StellaOption[]>(() => [
  { label: '润色', value: 'polish' },
  { label: '扩写', value: 'expand' },
  { label: '回答问题', value: 'answer_questions' },
  { label: '按问题补齐', value: 'fix_issues', disabled: props.issueCodes.length === 0 }
])

const modeValue = computed<StellaOptionValue>({
  get: () => mode.value,
  set: value => { mode.value = value as NotebookAiMode }
})

const filledAnswers = computed(() =>
  props.definition.questions
    .map(question => ({ question_id: question.id, answer: (answers[question.id] ?? '').trim() }))
    .filter(item => item.answer)
)

const blocker = computed(() => {
  if (!props.versions) return '笔记还没读取完'
  if (mode.value === 'polish' && !props.text.trim()) return '先写一点内容再润色'
  if (mode.value === 'answer_questions' && !filledAnswers.value.length) return '至少回答一个问题'
  if (mode.value === 'fix_issues' && !props.issueCodes.length) return '这一章没有可以交给 AI 补齐的问题'
  return ''
})

// 应用失败后问题码变了：补齐模式失去可用码时退回扩写
watch(() => props.issueCodes.length, length => {
  if (!length && mode.value === 'fix_issues') mode.value = 'expand'
})

async function generate(forced?: NotebookAiMode) {
  if (forced) mode.value = forced
  if (blocker.value || !props.versions) return
  controller?.abort()
  controller = new AbortController()
  running.value = true
  partial.value = ''
  candidate.value = null
  error.value = null
  try {
    candidate.value = await notebookService.streamChapter({
      role_id: props.roleId,
      role_name: roleName.value,
      chapter: props.definition.id,
      mode: mode.value,
      existing_text: props.text,
      ...props.versions,
      ...(instruction.value.trim() && mode.value !== 'fix_issues' ? { instruction: instruction.value.trim() } : {}),
      ...(mode.value === 'answer_questions' ? { answers: filledAnswers.value } : {}),
      ...(mode.value === 'fix_issues' ? { issue_codes: props.issueCodes } : {})
    }, text => { partial.value += text }, controller.signal)
  } catch (failure) {
    if (!isCanceled(failure) && (failure as Error)?.name !== 'AbortError') error.value = requestFailure(failure)
  } finally {
    running.value = false
  }
}

function stop() {
  controller?.abort()
}

function accept() {
  if (!candidate.value) return
  emit('accept', candidate.value.candidate_text)
  discard()
}

function discard() {
  candidate.value = null
  partial.value = ''
  error.value = null
}

/** 章节旁「让 AI 补齐这一章」直接以 fix_issues 发起 */
function runFix() {
  void generate('fix_issues')
}

onBeforeUnmount(() => controller?.abort())

defineExpose({ runFix, running })
</script>

<style scoped>
.nb-ai {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding-top: var(--spacing-lg);
  border-top: 1px solid var(--color-border-light);
}

.nb-ai__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.nb-ai__title {
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.nb-ai__hint,
.nb-ai__fix {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.nb-ai__fix {
  color: var(--color-warning);
}

.nb-ai__answers {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.nb-ai__answer {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.nb-ai__question {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.nb-ai__actions {
  display: flex;
  gap: var(--spacing-sm);
}

.nb-ai__gated {
  display: inline-flex;
}

.nb-ai__preview {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding: var(--spacing-md) var(--spacing-lg);
  border: 1px dashed var(--color-primary-cyan);
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
}

.nb-ai__preview-label {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-primary-cyan);
}

.nb-ai__preview-text {
  margin: 0;
  white-space: pre-wrap;
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-primary);
}

.nb-ai__preview.is-streaming .nb-ai__preview-text {
  color: var(--color-text-secondary);
}

.nb-ai__preview-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.nb-ai__preview-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.nb-ai__preview-note {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
