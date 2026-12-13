<template>
  <StellaGlassCard padding="md" aria-labelledby="proactive-title">
    <template #header><h3 id="proactive-title" class="card-title">主动消息</h3></template>
    <div class="proactive">
      <StellaStatusLight :status="LIGHT[view.tone]" :label="view.headline" />
      <p v-if="view.tier" class="proactive__line">{{ view.tier }}</p>
      <p v-if="view.detail" class="proactive__line">{{ view.detail }}</p>
      <p v-if="view.next" class="proactive__hint">{{ view.next }}</p>
      <div v-if="view.fix" class="proactive__actions">
        <StellaButton variant="text" size="sm" @click="router.push('/channels/wechat')">去微信渠道</StellaButton>
      </div>
    </div>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { StellaButton, StellaGlassCard, StellaStatusLight } from '@/components/ui'
import type { ProactiveStatus } from '@/api/world'
import { describeProactive, type ProactiveView } from '@/utils/proactiveStatus'

/**
 * 伴侣主页「心境」下方的「主动消息」（G21，D18）：今天已发 / 配额、关系等级与来源、最近一次没发的原因和下一次时间。
 * 数据随 world-state 一起来，刷新跟着日程走；后端读不出时显示「暂时读不出」，不猜。
 */
const props = defineProps<{ status: ProactiveStatus | null; name: string; channelRunning?: boolean }>()

const router = useRouter()
const LIGHT: Record<ProactiveView['tone'], 'ok' | 'warn' | 'offline' | 'unknown'> = {
  ok: 'ok',
  waiting: 'warn',
  off: 'offline',
  unknown: 'unknown'
}
const view = computed(() => describeProactive(props.status, { name: props.name, channelRunning: props.channelRunning }))
</script>

<style scoped>
.card-title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.proactive {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.proactive__line {
  margin: 0;
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.proactive__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.proactive__actions {
  display: flex;
}
</style>
