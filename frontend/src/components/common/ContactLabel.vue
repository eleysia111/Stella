<template>
  <!-- D25 §7：全站统一「头像 + 名字」；entity_id 原值只在悬停提示里 -->
  <span class="contact-label" :class="{ 'is-masked': masked, 'is-compact': compact }" :title="entityId">
    <StellaAvatar :name="name" :src="directory.avatarSrc(entityId)" :size="size" />
    <span class="contact-label__name">{{ name }}</span>
  </span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaAvatar } from '@/components/ui'
import { useContactDirectoryStore } from '@/stores/contactDirectory'

const props = withDefaults(defineProps<{ entityId: string; size?: 24 | 32 | 40; compact?: boolean }>(), {
  size: 24,
  compact: false
})

const directory = useContactDirectoryStore()
const name = computed(() => directory.displayName(props.entityId))
/** 只有脱敏 ID（`微信用户 ··ab12`）时名字弱化成辅助色，但仍用普通字体 */
const masked = computed(() => directory.isMasked(props.entityId))
</script>

<style scoped>
.contact-label {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-sm);
  min-width: 0;
  max-width: 100%;
  vertical-align: middle;
}

.contact-label.is-compact {
  gap: var(--spacing-xs);
}

.contact-label__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-primary);
}

.contact-label.is-masked .contact-label__name {
  color: var(--color-text-tertiary);
}
</style>
