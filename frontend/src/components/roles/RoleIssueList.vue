<template>
  <ul v-if="issues.length" class="role-issues" :aria-label="label">
    <li v-for="(issue, index) in issues" :key="`${issue.code}-${issue.path}-${index}`" class="role-issues__item">
      <span class="role-issues__where">{{ where(issue) }}</span>
      <span class="role-issues__message">{{ issue.message }}</span>
    </li>
  </ul>
</template>

<script setup lang="ts">
import type { RoleValidationIssue } from '@/api/roles'

/**
 * 角色包校验诊断（N2 契约 §7）：后端给出包内相对路径、能定位时带行列号；
 * 前端照原样列出，不解析包、不猜哪里错了。
 */
withDefaults(defineProps<{ issues: RoleValidationIssue[]; label?: string }>(), { label: '角色包校验问题' })

function where(issue: RoleValidationIssue) {
  const position = issue.line ? `:${issue.line}${issue.column ? `:${issue.column}` : ''}` : ''
  return `${issue.path}${position}`
}
</script>

<style scoped>
.role-issues {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.role-issues__item {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
  padding-left: var(--spacing-sm);
  border-left: 2px solid var(--color-error);
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
}

.role-issues__where {
  font-family: var(--font-family-mono);
  color: var(--color-text-tertiary);
}

.role-issues__message {
  color: var(--color-text-secondary);
}
</style>
