<template>
  <ElAvatar
    class="stella-avatar"
    :size="size"
    :src="src || undefined"
    :alt="name"
    shape="circle"
    fit="cover"
  >
    <span class="stella-avatar__fallback" aria-hidden="true">{{ initial }}</span>
  </ElAvatar>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { ElAvatar } from 'element-plus'

/** 圆形头像；没有图或加载失败时显示名字首字（ElAvatar 自带失败回退到默认插槽）。 */
const props = withDefaults(defineProps<{ src?: string | null; name: string; size?: 24 | 32 | 40 | 64 }>(), {
  src: null,
  size: 32
})

const initial = computed(() => Array.from(props.name.trim())[0] ?? '?')
</script>

<style scoped>
.stella-avatar {
  --el-avatar-bg-color: var(--color-bg-hover);
  --el-avatar-text-color: var(--color-text-secondary);
  flex-shrink: 0;
  border: 1px solid var(--color-border-light);
}

.stella-avatar__fallback {
  font-weight: var(--font-weight-medium);
}
</style>
