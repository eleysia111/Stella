<template>
  <section
    class="stella-glass-card glass-card"
    :class="[`stella-glass-card--pad-${padding}`, { 'is-glow': glow === 'cyan', 'is-hoverable': hoverable, 'has-chip': chip }]"
  >
    <span v-if="chip" class="stella-glass-card__chip">{{ chip }}</span>
    <header v-if="title || $slots.header || $slots.actions" class="stella-glass-card__header">
      <slot name="header">
        <h3 class="stella-glass-card__title">{{ title }}</h3>
      </slot>
      <!-- 标题行右侧的操作：省掉 footer 一整行，控制台这类要一屏放下的页面用 -->
      <div v-if="$slots.actions" class="stella-glass-card__actions"><slot name="actions" /></div>
    </header>
    <div class="stella-glass-card__body">
      <slot />
    </div>
    <footer v-if="$slots.footer" class="stella-glass-card__footer">
      <slot name="footer" />
    </footer>
  </section>
</template>

<script setup lang="ts">
/**
 * glow 只有 cyan / none（主题 B 下是强调色细描边，不发光）；hoverable 只换边框，不上浮、不流光。
 * chip：贴在上边框的小胶囊标签（DESIGN.md §5.2，参考 sakura），用于需要强调分组的卡片。
 */
withDefaults(
  defineProps<{
    padding?: 'sm' | 'md' | 'lg'
    glow?: 'cyan' | 'none'
    hoverable?: boolean
    title?: string
    chip?: string
  }>(),
  { padding: 'md', glow: 'none', hoverable: false, title: '', chip: '' }
)
</script>

<style scoped>
.stella-glass-card {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  border-radius: var(--radius-xl);
  color: var(--color-text-primary);
  transition: border-color var(--transition-normal) var(--easing-ease-out);
}

.stella-glass-card.has-chip {
  padding-top: var(--spacing-xl);
}

.stella-glass-card__chip {
  position: absolute;
  top: calc(-1 * var(--spacing-md));
  left: var(--spacing-lg);
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 var(--spacing-md);
  border: 1px solid var(--color-primary-tint-line);
  border-radius: var(--radius-full);
  background: var(--color-primary-tint);
  color: var(--color-primary-pressed);
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-semibold);
  line-height: 1;
}

.stella-glass-card--pad-sm {
  padding: var(--spacing-md);
}

.stella-glass-card--pad-md {
  padding: var(--spacing-lg);
}

.stella-glass-card--pad-lg {
  padding: var(--spacing-xl);
}

.stella-glass-card.is-glow {
  border: var(--glow-border);
  box-shadow: var(--glow-shadow);
}

.stella-glass-card.is-hoverable:hover {
  border: var(--glow-border);
}

.stella-glass-card__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.stella-glass-card__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
}

.stella-glass-card__actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  flex-shrink: 0;
}

.stella-glass-card__actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.stella-glass-card__footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--glass-border);
}
</style>
