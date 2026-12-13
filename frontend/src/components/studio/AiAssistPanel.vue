<template>
  <div class="ai-assist">
    <p class="ai-assist__label">用一两句话描述这个角色</p>
    <StellaTextarea
      v-model="brief"
      aria-label="角色描述"
      placeholder="例如：住在海边小镇的高中生，慢热，喜欢钓鱼"
      :rows="3"
      :maxlength="AI_BRIEF_MAX"
      show-count
      :disabled="running"
    />

    <p class="ai-assist__label">补充要求（可选）</p>
    <StellaTextarea
      v-model="instruction"
      aria-label="补充要求"
      placeholder="例如：再冷淡一点"
      :rows="2"
      :maxlength="AI_INSTRUCTION_MAX"
      :disabled="running"
    />

    <StellaSwitch v-if="hasExisting" v-model="polish" label="基于现有内容润色" :disabled="running" />

    <div class="ai-assist__actions">
      <StellaButton v-if="running" @click="stop">停止</StellaButton>
      <StellaButton v-else variant="primary" :disabled="!brief.trim() && !(polish && hasExisting)" @click="generate">
        {{ candidate || partial ? '重新生成' : '生成' }}
      </StellaButton>
    </div>

    <!-- 没有可用模型：给出去配置的入口，不显示成普通故障 -->
    <StellaAlert
      v-if="error?.code === 'NO_ACTIVE_PROVIDER'"
      type="warning"
      title="还没有可用的模型"
      description="先在供应商页配置并测试。"
    >
      <template #actions>
        <RouteButton to="/providers" size="sm" unavailable-text="供应商中心还没有开放">去配置</RouteButton>
      </template>
    </StellaAlert>
    <template v-else-if="error">
      <StellaInlineError :error="error" :retry="generate" />
      <StudioIssueList v-if="errorIssues.length" :issues="errorIssues" :revealable="false" label="候选没有通过的校验" />
    </template>

    <div v-if="running || partial || candidate" class="ai-assist__result" aria-live="polite">
      <div class="ai-assist__result-head">
        <StellaBadge tone="neutral" text="模型生成 · 请核对" />
        <StellaSpinner v-if="running" size="sm" show-label label="正在生成" />
        <span v-else-if="candidate" class="ai-assist__model">{{ candidate.provider_id }} · {{ candidate.model }}</span>
        <span v-else class="ai-assist__model">已停止，内容不完整</span>
      </div>
      <StellaCodeBlock :code="candidate?.candidate_text ?? partial" max-height="240px" aria-label="AI 候选" />
      <!-- 只有后端校验通过的完整候选才能写进编辑器；写进去后是未保存状态，不自动保存 -->
      <div class="ai-assist__actions">
        <StellaButton size="sm" variant="text" :disabled="running" @click="discard">丢弃</StellaButton>
        <StellaButton size="sm" :disabled="!candidate" @click="apply('insert')">插入到光标处</StellaButton>
        <StellaButton size="sm" variant="primary" :disabled="!candidate" @click="apply('replace')">替换全文</StellaButton>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCodeBlock,
  StellaInlineError,
  StellaSpinner,
  StellaSwitch,
  StellaTextarea
} from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  AI_BRIEF_MAX,
  AI_INSTRUCTION_MAX,
  roleStudioService,
  type AiTargetField,
  type DocIssue
} from '@/api/roleStudio'
import type { AiCandidate } from '@/utils/aiStream'
import StudioIssueList from './StudioIssueList.vue'

/**
 * AI 辅助（规划 §5.5，契约 R11）：工作室与新建向导共用。
 * 流式输出到只读候选框，可随时停止；候选不自动保存，由用户选择替换全文或插入到光标处。
 * 结构化目标（说话方式、作息）由后端保证候选能通过对应校验，前端不做文本转 YAML。
 */
const props = defineProps<{
  target: AiTargetField
  roleName: string
  roleId?: string
  /** 角色简介，作为描述的初始值 */
  defaultBrief?: string
  /** 编辑器里现有的内容；非空时才出现「基于现有内容润色」 */
  existingText: string
}>()

const emit = defineEmits<{ replace: [text: string]; insert: [text: string] }>()

const brief = ref(props.defaultBrief ?? '')
const instruction = ref('')
const polish = ref(false)
const running = ref(false)
const partial = ref('')
const candidate = ref<AiCandidate | null>(null)
const error = ref<RequestFailure | null>(null)
let controller: AbortController | null = null

const hasExisting = computed(() => props.existingText.trim() !== '')
const errorIssues = computed(() => (error.value?.details?.issues as DocIssue[] | undefined) ?? [])

async function generate() {
  controller?.abort()
  controller = new AbortController()
  const { signal } = controller
  running.value = true
  partial.value = ''
  candidate.value = null
  error.value = null
  try {
    candidate.value = await roleStudioService.streamAi(
      {
        role_name: props.roleName,
        brief_description: brief.value.trim(),
        target_field: props.target,
        ...(polish.value && hasExisting.value ? { existing_text: props.existingText } : {}),
        ...(instruction.value.trim() ? { instruction: instruction.value.trim() } : {}),
        ...(props.roleId ? { role_id: props.roleId } : {})
      },
      text => { partial.value += text },
      signal
    )
  } catch (failure) {
    // 用户点「停止」不算失败；已经收到的片段留着看，但不能写进编辑器
    if (!isCanceled(failure) && !signal.aborted) error.value = requestFailure(failure)
  } finally {
    if (controller?.signal === signal) running.value = false
  }
}

function stop() {
  controller?.abort()
  running.value = false
}

function discard() {
  partial.value = ''
  candidate.value = null
  error.value = null
}

function apply(mode: 'replace' | 'insert') {
  if (!candidate.value) return
  if (mode === 'replace') emit('replace', candidate.value.candidate_text)
  else emit('insert', candidate.value.candidate_text)
}

onBeforeUnmount(() => controller?.abort())
</script>

<style scoped>
.ai-assist {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.ai-assist__label {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.ai-assist__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

.ai-assist__result {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--glass-border);
}

.ai-assist__result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.ai-assist__model {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
