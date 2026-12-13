<template>
  <StellaGlassCard title="当前伴侣" padding="lg">
    <StellaSkeleton v-if="companionStore.loading && !companionStore.loaded" :rows="2" />
    <StellaInlineError v-else-if="companionStore.error" :error="companionStore.error" :retry="companionStore.load" />
    <StellaEmpty
      v-else-if="companionStore.activeRoleId === null"
      size="sm"
      title="没有运行中的伴侣"
      description="从角色库里选一个角色启用。"
    />
    <div v-else class="companion-card">
      <StellaAvatar :src="active?.avatar" :name="active?.name ?? '?'" :size="64" />
      <div class="companion-card__body">
        <p class="companion-card__name">{{ active?.name ?? '运行中的伴侣未知' }}</p>
        <StellaStatusLight
          v-if="active"
          status="ok"
          label="运行中"
        />
        <StellaStatusLight v-else status="unknown" label="后端未提供" detail="后端还没有返回运行中的伴侣（N2）" />
        <!-- 404（含 WORLD_NOT_CONFIGURED）：这个角色没有心境数据，整块不显示，与伴侣主页一致（F-V7） -->
        <p v-if="active && !moodMissing" class="companion-card__mood">
          <span class="companion-card__mood-label">今日心境</span>
          <StellaSpinner v-if="moodLoading" size="sm" />
          <span v-else-if="mood">{{ moodBandLabel(mood.band) }}</span>
          <span v-else-if="moodError" class="companion-card__muted">{{ moodError.message }}</span>
          <span v-else class="companion-card__muted">—</span>
        </p>
      </div>
    </div>

    <template #actions>
      <!-- 角色库未开放（N2 实现未交付、非 fixture 构建）时保持禁用并说明 -->
      <RouteButton to="/roles" unavailable-text="角色库还没有开放：要等后端角色切换（N2）实现交付">切换伴侣</RouteButton>
      <StellaButton variant="primary" :disabled="!active" @click="router.push('/companion/overview')">进入伴侣主页</StellaButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  StellaAvatar,
  StellaButton,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton,
  StellaSpinner,
  StellaStatusLight
} from '@/components/ui'
import RouteButton from './RouteButton.vue'
import { companionService, moodBandLabel, type CompanionMood } from '@/api/companion'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { roleDisplay, useCompanionStore } from '@/stores/companion'

const router = useRouter()
const companionStore = useCompanionStore()

const active = computed(() =>
  typeof companionStore.activeRoleId === 'string' ? roleDisplay(companionStore.activeRoleId) : null
)

const mood = ref<CompanionMood | null>(null)
const moodError = ref<RequestFailure | null>(null)
const moodLoading = ref(false)
/** 角色没有心境数据（接口 404）。不是故障，不显示报错 */
const moodMissing = ref(false)
let controller: AbortController | null = null

/** 心境是角色全局的；D24 起接口路径不带 scope。没登记的角色不请求 */
async function loadMood(roleId: string | null) {
  controller?.abort()
  mood.value = null
  moodError.value = null
  moodMissing.value = false
  if (!roleId || !companionStore.isRegistered(roleId)) return
  controller = new AbortController()
  const { signal } = controller
  moodLoading.value = true
  try {
    mood.value = await companionService.getMood(roleId, signal)
  } catch (error) {
    if (!isCanceled(error)) {
      const failure = requestFailure(error)
      if (failure.status === 404) moodMissing.value = true
      else moodError.value = failure
    }
  } finally {
    if (!signal.aborted) moodLoading.value = false
  }
}

watch(() => active.value?.roleId ?? null, loadMood, { immediate: true })

onBeforeUnmount(() => controller?.abort())
</script>

<style scoped>
.companion-card {
  display: flex;
  align-items: center;
  gap: var(--spacing-lg);
}

.companion-card__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.companion-card__name {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.companion-card__mood {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.companion-card__mood-label,
.companion-card__muted {
  color: var(--color-text-tertiary);
}

</style>
