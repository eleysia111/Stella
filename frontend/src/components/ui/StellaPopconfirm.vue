<template>
  <ElPopconfirm
    :title="title"
    :confirm-button-text="confirmText ?? (danger ? '删除' : '确定')"
    cancel-button-text="取消"
    :confirm-button-type="danger ? 'danger' : 'primary'"
    :width="240"
    hide-icon
    popper-class="stella-popconfirm"
    @confirm="emit('confirm')"
    @cancel="emit('cancel')"
  >
    <template #reference>
      <slot />
    </template>
  </ElPopconfirm>
</template>

<script setup lang="ts">
import { ElPopconfirm } from 'element-plus'

/** 行内轻量确认（如删除一行）；不可撤销的操作改用 feedback.confirm。 */
withDefaults(defineProps<{ title: string; danger?: boolean; confirmText?: string }>(), {
  danger: false,
  confirmText: undefined
})

const emit = defineEmits<{ confirm: []; cancel: [] }>()
</script>

<style>
.stella-popconfirm.el-popover {
  color: var(--color-text-primary);
  padding: var(--spacing-md);
}

.stella-popconfirm .el-button {
  border-radius: var(--radius-full);
}
</style>
