<template>
  <StellaGlassCard title="入门指引" padding="lg">
    <p class="onboarding-replay__text">
      在控制台重新显示第一次打开时的入门指引：伴侣、记忆、角色是什么，以及每一步现在的完成情况。
      只是重新显示，不会清除数据，也不会改动任何设置。
    </p>
    <template #footer>
      <StellaButton @click="replay">重新查看入门指引</StellaButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { useRouter } from 'vue-router'
import { StellaButton, StellaGlassCard } from '@/components/ui'
import { useOnboardingStore } from '@/stores/onboarding'

const router = useRouter()
const onboarding = useOnboardingStore()

function replay() {
  onboarding.startReplay()
  void router.push('/')
}
</script>

<style scoped>
.onboarding-replay__text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
