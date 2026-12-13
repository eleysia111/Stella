<template>
  <ElDrawer
    :model-value="visible"
    :size="size"
    :show-close="false"
    direction="rtl"
    class="stella-drawer"
    append-to-body
    @update:model-value="emit('update:visible', $event)"
    @closed="emit('closed')"
  >
    <template #header="{ close, titleId, titleClass }">
      <div class="stella-drawer__header">
        <h2 :id="titleId" :class="titleClass" class="stella-drawer__title">{{ title }}</h2>
        <StellaIconButton :icon="Close" label="关闭" size="sm" @click="close" />
      </div>
    </template>
    <div v-loading="loading" class="stella-drawer__body">
      <slot />
    </div>
    <template v-if="$slots.footer" #footer>
      <div class="stella-drawer__footer">
        <slot name="footer" />
      </div>
    </template>
  </ElDrawer>
</template>

<script setup lang="ts">
import { ElDrawer, vLoading } from 'element-plus'
import { Close } from '@element-plus/icons-vue'
import StellaIconButton from './StellaIconButton.vue'

/** 从右侧滑入，过渡 250ms（--transition-slow）。 */
withDefaults(
  defineProps<{
    visible: boolean
    title: string
    size?: string
    loading?: boolean
  }>(),
  { size: '440px', loading: false }
)

const emit = defineEmits<{ 'update:visible': [value: boolean]; closed: [] }>()
</script>

<style scoped>
.stella-drawer__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  width: 100%;
}

.stella-drawer__title {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.stella-drawer__body {
  min-height: 100%;
  color: var(--color-text-secondary);
}

.stella-drawer__footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}
</style>

<style>
.el-drawer.stella-drawer {
  --el-transition-duration: var(--transition-slow);
}

.el-drawer.stella-drawer .el-drawer__header {
  margin-bottom: 0;
  padding: var(--spacing-lg) var(--spacing-xl);
}

.el-drawer.stella-drawer .el-drawer__body {
  padding: var(--spacing-lg) var(--spacing-xl);
}

.el-drawer.stella-drawer .el-drawer__footer {
  padding: var(--spacing-md) var(--spacing-xl);
  border-top: 1px solid var(--glass-border);
}
</style>
