<template>
  <ul v-if="issues.length" class="studio-issues" :aria-label="label">
    <li v-for="(issue, index) in issues" :key="`${issue.code}-${issue.line}-${index}`">
      <StellaAlert
        :type="issue.severity === 'warning' ? 'warning' : 'error'"
        :title="issue.message"
        :description="where(issue)"
      >
        <template v-if="issue.line !== null && revealable" #actions>
          <StellaButton size="sm" variant="text" @click="emit('reveal', issue)">定位</StellaButton>
        </template>
      </StellaAlert>
    </li>
  </ul>
</template>

<script setup lang="ts">
import { StellaAlert, StellaButton } from '@/components/ui'
import type { DocIssue } from '@/api/roleStudio'

/**
 * 校验问题列表（规划 §5.4 保存流程第 1 步）：编辑器里已经用 marker 标出带行号的问题，
 * 这里在编辑器下方再列一遍，没有行号的问题只会出现在这里。文案用后端给的 message，不翻译 code。
 */
withDefaults(defineProps<{ issues: DocIssue[]; label?: string; revealable?: boolean }>(), {
  label: '校验问题',
  revealable: true
})

const emit = defineEmits<{ reveal: [issue: DocIssue] }>()

function where(issue: DocIssue) {
  if (issue.line === null) return issue.file
  return `${issue.file} 第 ${issue.line} 行${issue.column ? `第 ${issue.column} 列` : ''}`
}
</script>

<style scoped>
.studio-issues {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin: 0;
  padding: 0;
  list-style: none;
}
</style>
