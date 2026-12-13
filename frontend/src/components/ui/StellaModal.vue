<template>
  <ElDialog
    :model-value="visible"
    :width="width"
    :close-on-click-modal="closeOnClickModal"
    :show-close="false"
    class="stella-modal"
    append-to-body
    @update:model-value="emit('update:visible', $event)"
    @closed="emit('closed')"
  >
    <template #header="{ close, titleId, titleClass }">
      <div class="stella-modal__header">
        <h2 :id="titleId" :class="titleClass" class="stella-modal__title">{{ title }}</h2>
        <StellaIconButton :icon="Close" label="关闭" size="sm" @click="close" />
      </div>
    </template>
    <div v-loading="loading" class="stella-modal__body">
      <slot />
    </div>
    <template v-if="$slots.footer" #footer>
      <div class="stella-modal__footer">
        <slot name="footer" />
      </div>
    </template>
  </ElDialog>
</template>

<script setup lang="ts">
import { ElDialog, vLoading } from 'element-plus'
import { Close } from '@element-plus/icons-vue'
import StellaIconButton from './StellaIconButton.vue'

/** 默认不允许点遮罩关闭，避免误触丢失表单；footer 按钮右对齐，主按钮放最右。 */
withDefaults(
  defineProps<{
    visible: boolean
    title: string
    width?: string
    closeOnClickModal?: boolean
    loading?: boolean
  }>(),
  { width: '520px', closeOnClickModal: false, loading: false }
)

const emit = defineEmits<{ 'update:visible': [value: boolean]; closed: [] }>()
</script>

<style scoped>
.stella-modal__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.stella-modal__title {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.stella-modal__body {
  color: var(--color-text-secondary);
  line-height: var(--line-height-relaxed);
}

.stella-modal__footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}
</style>

<style>
.el-dialog.stella-modal {
  padding: var(--spacing-xl);
}

.el-dialog.stella-modal .el-dialog__header {
  padding-bottom: var(--spacing-md);
}

.el-dialog.stella-modal .el-dialog__body {
  padding: var(--spacing-lg) 0;
}

.el-dialog.stella-modal .el-dialog__footer {
  padding-top: var(--spacing-md);
}
</style>
