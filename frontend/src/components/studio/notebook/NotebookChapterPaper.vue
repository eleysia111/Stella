<template>
  <article class="nb-paper" :aria-labelledby="`nb-title-${definition.id}`">
    <header class="nb-paper__head">
      <h3 :id="`nb-title-${definition.id}`" class="nb-paper__title">{{ definition.title }}</h3>
      <StellaBadge v-if="definition.required" status="info" text="必填" />
      <StellaBadge v-if="dirty" status="warning" text="未保存" />
    </header>

    <!-- 引导问题由服务端 chapter_definitions 下发 -->
    <ul class="nb-paper__questions" aria-label="引导问题">
      <li v-for="question in definition.questions" :key="question.id">{{ question.text }}</li>
    </ul>

    <p v-if="timeHint" class="nb-paper__time">{{ timeHint }}</p>

    <!-- 应用时发现的本章问题；每条后面放能直接去处理的入口 -->
    <div v-if="issues.length" class="nb-paper__issues" role="alert">
      <div v-for="issue in issues" :key="issue.code" class="nb-paper__issue">
        <p class="nb-paper__issue-text">{{ issue.message }}</p>
        <StellaButton v-if="issue.code === 'SOURCE_SECTION_UNMAPPABLE'" size="sm" variant="assist" @click="emit('open-advanced')">
          去高级编辑
        </StellaButton>
        <StellaButton v-else-if="issue.code === 'AVATAR_REQUIRED'" size="sm" @click="emit('open-assets')">去上传头像</StellaButton>
      </div>
      <p v-if="unmappable" class="nb-paper__issue-note">
        这一章对应的原设定没法在不改动其他内容的前提下自动改写。请在「高级」里直接修改人设，笔记里的这章可以先保留。
      </p>
      <StellaButton v-if="fixCodes.length" size="sm" :disabled="disabled || aiPanel?.running" @click="aiPanel?.runFix()">
        让 AI 补齐这一章
      </StellaButton>
    </div>

    <StellaTextarea
      :model-value="modelValue"
      class="nb-paper__text"
      :aria-label="`${definition.title}正文`"
      :placeholder="placeholder"
      :autosize="{ minRows: 8, maxRows: 24 }"
      :maxlength="CHAPTER_MAX"
      show-count
      :disabled="disabled"
      :error="issues.some(item => item.code !== 'AVATAR_REQUIRED')"
      @update:model-value="emit('update:modelValue', String($event ?? ''))"
    />

    <NotebookAiPanel
      ref="aiPanel"
      :role-id="roleId"
      :definition="definition"
      :text="modelValue"
      :versions="versions"
      :issue-codes="fixCodes"
      :disabled="disabled"
      @accept="text => emit('update:modelValue', text)"
    />
  </article>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { StellaBadge, StellaButton, StellaTextarea } from '@/components/ui'
import { CHAPTER_MAX, fixableCodes, type ChapterDefinition, type ChapterIssue, type NotebookVersions } from '@/api/notebook'
import NotebookAiPanel from './NotebookAiPanel.vue'

/** 一章笔记（工坊和向导共用）：正文是普通多行文本，不用代码编辑器（审计 §5.1） */
const props = defineProps<{
  roleId: string
  definition: ChapterDefinition
  modelValue: string
  versions: NotebookVersions | null
  issues: ChapterIssue[]
  dirty?: boolean
  disabled?: boolean
}>()
const emit = defineEmits<{
  'update:modelValue': [value: string]
  'open-advanced': []
  'open-assets': []
}>()

const aiPanel = ref<InstanceType<typeof NotebookAiPanel> | null>(null)

const fixCodes = computed(() => fixableCodes(props.issues, props.definition))
const unmappable = computed(() => props.issues.some(item => item.code === 'SOURCE_SECTION_UNMAPPABLE'))
const placeholder = computed(() => `用自然的话写下来，不用讲究格式。例如回答上面的问题：${props.definition.questions[0]?.text ?? ''}`)

/** 日常、节日章：告诉用户能被识别的时间说法（契约 §5.4 time_support），不要求填技术字段 */
const timeHint = computed(() => {
  const support = props.definition.time_support
  if (!support) return ''
  const terms = [...new Set(support.terms.filter(item => !item.issue_code).map(item => item.term))]
  const ambiguous = [...new Set(support.terms.filter(item => item.issue_code).map(item => item.term))]
  const parts = [`时间可以写成「${terms.join('、')}」，或 7:30 这样的时刻；日期写公历几月几日`]
  if (!support.lunar_supported) parts.push('暂不支持农历')
  if (!support.relative_dates_supported) parts.push('「明天」「晚一点」这类说法排不进日程')
  if (ambiguous.length) parts.push(`「${ambiguous.join('、')}」跨越了她原有的时段，最好写具体时刻`)
  return `${parts.join('；')}。`
})
</script>

<style scoped>
.nb-paper {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-width: 0;
}

.nb-paper__head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.nb-paper__title {
  margin: 0;
  font-size: var(--font-size-h3);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-tight);
  color: var(--color-text-primary);
}

.nb-paper__questions {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  margin: 0;
  padding-left: var(--spacing-lg);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.nb-paper__time {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.nb-paper__issues {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-sm);
  padding: var(--spacing-md) var(--spacing-lg);
  border: 1px solid color-mix(in srgb, var(--color-error) 45%, transparent);
  border-radius: var(--radius-md);
  background: color-mix(in srgb, var(--color-error) 5%, var(--color-bg-primary));
}

.nb-paper__issue {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

.nb-paper__issue-text {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-error);
}

.nb-paper__issue-note {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.nb-paper__text :deep(textarea) {
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
}
</style>
