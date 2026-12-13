<template>
  <figure class="stella-code-block">
    <figcaption v-if="language" class="stella-code-block__language">{{ language }}</figcaption>
    <pre
      class="stella-code-block__body"
      :style="{ maxHeight }"
      tabindex="0"
      :aria-label="ariaLabel || (language ? `${language} 代码` : '代码')"
    ><code>{{ code }}</code></pre>
  </figure>
</template>

<script setup lang="ts">
/**
 * 只做展示（编辑器用 StellaCodeEditor）：13px mono、--color-bg-primary 底、--radius-sm。
 * 超过 maxHeight 时内部滚动；可聚焦，键盘可以滚动长内容。
 */
withDefaults(defineProps<{ code: string; language?: string; maxHeight?: string; ariaLabel?: string }>(), {
  language: '',
  maxHeight: '320px',
  ariaLabel: ''
})
</script>

<style scoped>
.stella-code-block {
  margin: 0;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-sm);
  background: var(--color-bg-primary);
}

.stella-code-block__language {
  padding: var(--spacing-xs) var(--spacing-md);
  border-bottom: 1px solid var(--color-border-light);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.stella-code-block__body {
  margin: 0;
  padding: var(--spacing-md);
  overflow: auto;
  font-family: var(--font-family-mono);
  font-size: var(--font-size-code);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
  white-space: pre-wrap;
  word-break: break-all;
}

/* 全局 code 样式带底色与内边距（行内代码用），块内要去掉，否则每行一块底色 */
.stella-code-block__body code {
  padding: 0;
  border-radius: 0;
  background: none;
  font: inherit;
  color: inherit;
}

.stella-code-block__body:focus-visible {
  outline: var(--focus-ring);
  outline-offset: -1px;
}
</style>
