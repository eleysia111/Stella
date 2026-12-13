<template>
  <div class="console">
    <StellaSkeleton v-if="!systemStore.state && !systemStore.stateError" :rows="6" />

    <!-- A. 入门状态（规划 §5.1）：左对齐说明 + 清单，不做居中大标题 -->
    <template v-else-if="onboarding && (!onboarding.complete || onboardingStore.replaying)">
      <!-- F-V2：从设置里重新查看。只是本地重新显示，入门是否完成仍以后端为准 -->
      <StellaAlert
        v-if="onboarding.complete"
        type="info"
        title="正在重新查看入门指引"
        description="这里只是重新显示，不会清除数据，也不会改动设置。"
      >
        <template #actions>
          <StellaButton size="sm" @click="onboardingStore.stopReplay">回到控制台</StellaButton>
        </template>
      </StellaAlert>
      <section class="console__intro" aria-labelledby="console-intro-title">
        <h2 id="console-intro-title" class="console__heading">开始使用 Stella</h2>
        <ul class="console__concepts">
          <li v-for="concept in CONCEPTS" :key="concept.title">
            <!-- 卡片底保证文字压在星空背景上时的对比度 -->
            <StellaGlassCard padding="md" class="console__concept-card">
              <div class="console__concept">
                <ElIcon class="console__concept-icon" aria-hidden="true"><component :is="concept.icon" /></ElIcon>
                <div>
                  <p class="console__concept-title">{{ concept.title }}</p>
                  <p class="console__concept-text">{{ concept.text }}</p>
                </div>
              </div>
            </StellaGlassCard>
          </li>
        </ul>
      </section>

      <StellaGlassCard title="入门清单" padding="lg">
        <StellaChecklist :items="steps">
          <template #action-backend>
            <RouteButton v-if="!onboarding.backend_ok" to="/settings" size="sm">查看连接设置</RouteButton>
          </template>
          <template #action-provider>
            <RouteButton v-if="!onboarding.provider_ready" to="/providers" variant="primary" size="sm" unavailable-text="供应商中心还没有开放">
              去配置
            </RouteButton>
          </template>
          <template #action-role>
            <div v-if="!onboarding.role_ready" class="console__choices">
              <RouteButton to="/roles" size="sm" unavailable-text="角色库还没有开放">使用内置角色</RouteButton>
              <RouteButton to="/roles?action=import" size="sm" unavailable-text="角色库还没有开放">导入角色包</RouteButton>
              <RouteButton to="/roles/new" size="sm" unavailable-text="新建角色还没有开放">新建角色</RouteButton>
            </div>
          </template>
          <template #action-companion>
            <RouteButton
              v-if="!onboarding.companion_active"
              to="/roles"
              variant="primary"
              size="sm"
              unavailable-text="角色库还没有开放：要等后端角色切换（N2）实现交付"
            >
              选择并启用
            </RouteButton>
          </template>
        </StellaChecklist>

        <StellaInlineError v-if="!onboarding.backend_ok && systemStore.healthError" :error="systemStore.healthError" :retry="systemStore.checkHealth" />
        <StellaAlert
          v-else-if="!onboarding.backend_ok && backendMessage"
          type="error"
          title="Stella 服务连接异常"
          :description="backendMessage"
        />
      </StellaGlassCard>
    </template>

    <!-- B. 控制台状态；系统状态读取失败时也走这里，其余卡片照常工作 -->
    <template v-else>
      <!-- 只给状态码文案会让人误以为是记录丢了，这里先说清楚读不到的是什么、影响哪些卡片 -->
      <StellaGlassCard v-if="systemStore.stateError" title="无法读取系统状态" padding="md">
        <p class="console__note">入门进度、待重启的修改和最近备份暂时看不到，其余卡片不受影响。</p>
        <StellaInlineError :error="systemStore.stateError" :retry="systemStore.fetchState" />
      </StellaGlassCard>

      <!-- F-V3：1440×900 一屏放下。第一行伴侣 8 + 健康 4；第二行三张等宽小卡；最后一行最近操作通栏 -->
      <div class="console__grid">
        <ConsoleCompanionCard class="console__span-8" />
        <ConsoleHealthCard class="console__span-4" />
        <ConsoleProviderCard ref="providerCard" class="console__span-4" />
        <ConsoleDataCard class="console__span-4" />
        <ConsolePendingCard class="console__span-4" :pending="systemStore.pendingRestart" :reminders="reminders" />
        <ConsoleRecentLogs ref="logsCard" class="console__span-12" />
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElIcon } from 'element-plus'
import { Collection, MagicStick, User } from '@element-plus/icons-vue'
import {
  StellaAlert,
  StellaButton,
  StellaChecklist,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton
} from '@/components/ui'
import ConsoleCompanionCard from '@/components/console/ConsoleCompanionCard.vue'
import ConsoleDataCard from '@/components/console/ConsoleDataCard.vue'
import ConsoleHealthCard from '@/components/console/ConsoleHealthCard.vue'
import ConsolePendingCard from '@/components/console/ConsolePendingCard.vue'
import ConsoleProviderCard from '@/components/console/ConsoleProviderCard.vue'
import ConsoleRecentLogs from '@/components/console/ConsoleRecentLogs.vue'
import RouteButton from '@/components/console/RouteButton.vue'
import { useCompanionStore } from '@/stores/companion'
import { useOnboardingStore } from '@/stores/onboarding'
import { useSystemStore } from '@/stores/system'
import { consoleReminders, onboardingSteps } from '@/utils/console'

/**
 * 控制台 `/`（规划 §5.1）：同一页两种状态，由 `GET /v1/system/state` 的 onboarding 决定（返工文档 N5）。
 * 入门完成后不再退回入门页；之后哪一步失效，在「待处理」里提醒。
 */
const REFRESH_INTERVAL_MS = 30000

const CONCEPTS = [
  { title: '伴侣', text: '一个按自己作息生活、会记住你们对话的角色。', icon: User },
  { title: '记忆', text: '她记住的事情、对你的印象、你们之间的关系，都能在这里查看。', icon: Collection },
  { title: '角色', text: '可以导入别人做好的角色包，也可以自己捏一个，随时切换。', icon: MagicStick }
]

const systemStore = useSystemStore()
const companionStore = useCompanionStore()
const onboardingStore = useOnboardingStore()

const logsCard = ref<InstanceType<typeof ConsoleRecentLogs> | null>(null)
const providerCard = ref<InstanceType<typeof ConsoleProviderCard> | null>(null)

const onboarding = computed(() => systemStore.state?.onboarding ?? null)
const steps = computed(() => (onboarding.value ? onboardingSteps(onboarding.value) : []))
const reminders = computed(() => (onboarding.value ? consoleReminders(onboarding.value) : []))

const backendMessage = computed(() => {
  const api = systemStore.health?.api
  return api && api.status !== 'ok' ? api.message : ''
})

let timer: ReturnType<typeof setInterval> | null = null

function refreshAll() {
  systemStore.refresh()
  logsCard.value?.load()
  providerCard.value?.load()
}

onMounted(() => {
  systemStore.refresh()
  if (!companionStore.loaded && !companionStore.loading) companionStore.load()
  timer = setInterval(() => {
    // 页面不可见时不轮询，回来后下一拍再刷新
    if (document.visibilityState === 'visible') refreshAll()
  }, REFRESH_INTERVAL_MS)
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})
</script>

<style scoped>
.console {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.console__heading {
  margin: 0 0 var(--spacing-lg);
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.console__concepts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--spacing-lg);
  margin: 0;
  padding: 0;
  list-style: none;
}

.console__concept-card {
  height: 100%;
}

.console__concept {
  display: flex;
  align-items: flex-start;
  gap: var(--spacing-md);
}

.console__concept-icon {
  flex-shrink: 0;
  margin-top: var(--spacing-xs);
  font-size: var(--font-size-subhead);
  color: var(--color-primary-cyan);
}

.console__concept-title {
  margin: 0 0 var(--spacing-xs);
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.console__concept-text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.console__note {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.console__choices {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}


/* 12 栅格，按行排；同一行的卡片等高 */
.console__grid {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: var(--spacing-lg);
  align-items: stretch;
}

.console__grid > * {
  min-width: 0;
}

.console__span-4 {
  grid-column: span 4;
}

.console__span-8 {
  grid-column: span 8;
}

.console__span-12 {
  grid-column: span 12;
}
</style>
