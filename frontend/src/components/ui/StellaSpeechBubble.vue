<template>
  <figure class="stella-speech-bubble">
    <blockquote class="stella-speech-bubble__text">“{{ text }}”</blockquote>
    <figcaption v-if="speaker || sourceLabel" class="stella-speech-bubble__source">
      {{ [speaker, sourceLabel].filter(Boolean).join(' · ') }}
    </figcaption>
  </figure>
</template>

<script setup lang="ts">
/** 左侧 2px 实色青条，不发光；出处必须如实标注（例如「白羽的自述 · 模型生成」）。 */
withDefaults(defineProps<{ text: string; speaker?: string; sourceLabel?: string }>(), {
  speaker: '',
  sourceLabel: ''
})
</script>

<style scoped>
.stella-speech-bubble {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin: 0;
  padding: var(--spacing-xs) 0 var(--spacing-xs) var(--spacing-lg);
  border-left: 2px solid var(--color-primary-cyan);
}

.stella-speech-bubble__text {
  margin: 0;
  font-size: var(--font-size-subhead);
  line-height: 1.75;
  color: var(--color-text-primary);
}

.stella-speech-bubble__source {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
