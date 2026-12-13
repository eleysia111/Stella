<template>
  <ElDropdown
    trigger="click"
    placement="bottom-end"
    :disabled="disabled"
    popper-class="stella-dropdown__popper"
    @command="emit('select', $event)"
  >
    <!-- 触发器根节点必须是能接收 ref 的元素：StellaIconButton 外层是 Tooltip，ElDropdown 挂不上，所以这里直接用 ElButton -->
    <slot>
      <ElButton class="stella-dropdown__trigger" :icon="MoreFilled" :aria-label="label" :title="label" :disabled="disabled" circle />
    </slot>
    <template #dropdown>
      <ElDropdownMenu>
        <ElDropdownItem
          v-for="item in ordered"
          :key="item.value"
          :command="item.value"
          :disabled="item.disabled"
          :divided="item.divided || (item.danger && item === firstDanger)"
          :class="{ 'is-danger': item.danger }"
        >
          <ElIcon v-if="item.icon" aria-hidden="true"><component :is="item.icon" /></ElIcon>
          {{ item.label }}
        </ElDropdownItem>
      </ElDropdownMenu>
    </template>
  </ElDropdown>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { ElButton, ElDropdown, ElDropdownItem, ElDropdownMenu, ElIcon } from 'element-plus'
import { MoreFilled } from '@element-plus/icons-vue'
import type { StellaIcon } from './shared'

export interface StellaDropdownItem {
  label: string
  value: string
  icon?: StellaIcon
  danger?: boolean
  disabled?: boolean
  divided?: boolean
}

/**
 * 「更多」菜单（积木规范 §4.1）。危险项红字、排在最后，前面自动加分隔线；
 * 默认触发器是带 aria-label 的「更多」图标按钮，也可以用默认插槽换成别的按钮。
 */
const props = withDefaults(defineProps<{ items: StellaDropdownItem[]; label?: string; disabled?: boolean }>(), {
  label: '更多操作',
  disabled: false
})

const emit = defineEmits<{ select: [value: string] }>()

const ordered = computed(() => [...props.items.filter(item => !item.danger), ...props.items.filter(item => item.danger)])
const firstDanger = computed(() => ordered.value.find(item => item.danger))
</script>

<style scoped>
/* 与 StellaIconButton 的 ghost 变体同一套外观 */
.stella-dropdown__trigger {
  --el-button-bg-color: transparent;
  --el-button-border-color: transparent;
  --el-button-text-color: var(--color-text-secondary);
  --el-button-hover-bg-color: var(--color-bg-hover);
  --el-button-hover-border-color: transparent;
  --el-button-hover-text-color: var(--color-text-primary);
  --el-button-active-bg-color: var(--color-bg-hover);
  --el-button-active-border-color: transparent;
  --el-button-active-text-color: var(--color-text-primary);
  transition:
    background-color var(--transition-fast) var(--easing-ease-out),
    color var(--transition-fast) var(--easing-ease-out);
}

.stella-dropdown__trigger:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-dropdown__trigger.is-disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
</style>

<style>
/* popper 挂在 body 下，不能用 scoped */
.stella-dropdown__popper .el-dropdown-menu__item {
  gap: var(--spacing-sm);
  font-size: var(--font-size-body);
}

.stella-dropdown__popper .el-dropdown-menu__item.is-danger:not(.is-disabled) {
  color: var(--color-error);
}
</style>
