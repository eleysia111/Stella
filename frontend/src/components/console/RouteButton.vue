<template>
  <StellaTooltip v-if="!available" :content="unavailableText">
    <!-- 禁用按钮不触发鼠标事件，Tooltip 挂在外层 span 上 -->
    <span class="route-button__wrap" tabindex="0">
      <StellaButton :variant="variant" :size="size" disabled>
        <slot />
      </StellaButton>
    </span>
  </StellaTooltip>
  <StellaButton v-else :variant="variant" :size="size" @click="router.push(to)">
    <slot />
  </StellaButton>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { StellaButton, StellaTooltip, type StellaButtonVariant, type StellaSize } from '@/components/ui'

/**
 * 指向尚未落地页面（角色库、供应商中心等）的按钮：路由还没注册时禁用并说明，
 * 页面合入后自动可用，不需要回头改控制台（返工文档 §3.2：依赖未合入时不露出可用入口）。
 */
const props = withDefaults(
  defineProps<{
    to: string
    variant?: StellaButtonVariant
    size?: StellaSize
    unavailableText?: string
  }>(),
  { variant: 'secondary', size: 'md', unavailableText: '这个页面还没有开放' }
)

const router = useRouter()

const available = computed(() => router.resolve(props.to).name !== 'NotFound')
</script>

<style scoped>
.route-button__wrap {
  display: inline-flex;
  border-radius: var(--radius-full);
}

.route-button__wrap:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}
</style>
