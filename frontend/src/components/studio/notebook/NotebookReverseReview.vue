<template>
  <StellaModal :visible="Boolean(candidate)" title="AI 从现有设定整理的笔记" width="760px" @update:visible="value => !value && emit('discard')">
    <StellaAlert
      type="warning"
      title="请逐章检查后再采纳"
      description="这是 AI 从角色现有文件整理出的摘要，不保证每句都忠实。可以直接在下面修改；采纳后才会保存，不会改动角色文件。"
    />
    <div class="nb-review">
      <label v-for="definition in definitions" :key="definition.id" class="nb-review__chapter">
        <span class="nb-review__title">{{ definition.title }}</span>
        <StellaTextarea
          v-model="chapters[definition.id]"
          :aria-label="`${definition.title}整理结果`"
          :autosize="{ minRows: 2, maxRows: 8 }"
          :maxlength="CHAPTER_MAX"
          placeholder="现有设定里没有这一章的内容"
          :disabled="busy"
        />
      </label>
    </div>
    <StellaInlineError v-if="error" :error="error" />
    <template #footer>
      <StellaButton variant="ghost" :disabled="busy" @click="emit('discard')">丢弃</StellaButton>
      <StellaButton variant="primary" :loading="busy" @click="emit('accept', { ...chapters })">采纳并保存</StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { StellaAlert, StellaButton, StellaInlineError, StellaModal, StellaTextarea } from '@/components/ui'
import { CHAPTER_MAX, emptyChapters, type ChapterDefinition, type NotebookChapters, type ReverseCandidate } from '@/api/notebook'
import type { RequestFailure } from '@/api/response'

/** 反向整理的候选（契约 §4 reverse / accept-reverse）：用户可以改，采纳才保存 */
const props = defineProps<{
  candidate: ReverseCandidate | null
  definitions: ChapterDefinition[]
  busy: boolean
  error: RequestFailure | null
}>()
const emit = defineEmits<{ accept: [chapters: NotebookChapters]; discard: [] }>()

const chapters = ref<NotebookChapters>(emptyChapters())

watch(() => props.candidate, value => {
  if (value) chapters.value = { ...value.candidate_chapters }
}, { immediate: true })
</script>

<style scoped>
.nb-review {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  max-height: 45vh;
  margin-top: var(--spacing-lg);
  overflow-y: auto;
}

.nb-review__chapter {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.nb-review__title {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}
</style>
