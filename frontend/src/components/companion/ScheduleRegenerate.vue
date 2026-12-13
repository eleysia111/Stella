<template>
  <div v-if="supported" class="schedule-regenerate">
    <!-- 降级只在日程卡片里提示，不进顶栏、不发系统通知（V1.1-PLAN §4.1） -->
    <StellaAlert
      v-if="world.plan_source === 'seed_fallback'"
      type="warning"
      title="今天的日程是按规则抽取的"
      :description="`用模型生成日程时失败：${fallbackReasonLabel(world.fallback_reason_code)}。已退回规则抽取，可能和天气、约定对不上。`"
    >
      <template #actions>
        <RouteButton to="/diagnostics" size="sm" variant="text" unavailable-text="诊断页还没有开放">在运行日志里查看</RouteButton>
      </template>
    </StellaAlert>

    <div class="schedule-regenerate__row">
      <span class="schedule-regenerate__source">{{ sourceText }}</span>
      <StellaTooltip :content="disabledReason ?? ''" :disabled="!disabledReason">
        <!-- 禁用的按钮收不到悬停，外面包一层让说明能出来 -->
        <span class="schedule-regenerate__trigger">
          <StellaPopconfirm v-if="!disabledReason" :title="confirmTitle" confirm-text="重新生成" @confirm="regenerate">
            <StellaButton size="sm" :loading="working">从现在开始重新生成</StellaButton>
          </StellaPopconfirm>
          <StellaButton v-else size="sm" disabled>从现在开始重新生成</StellaButton>
        </span>
      </StellaTooltip>
    </div>

    <!-- 供应商不够格时禁用说明要能点进供应商页；没测过生成只弱提示、不禁用（V1.1.1 G7） -->
    <p v-if="providerNote" class="schedule-regenerate__note" :class="{ 'is-blocked': Boolean(gate.blocked) }">
      <span>{{ providerNote }}</span>
      <RouteButton v-if="gate.linkToProviders" to="/providers" size="sm" variant="text" unavailable-text="供应商中心还没有开放">
        {{ gate.blocked ? '去供应商页' : '去测试' }}
      </RouteButton>
    </p>

    <p v-if="nothingLeft" class="schedule-regenerate__note" role="status">{{ NOTHING_LEFT_TEXT }}，这次没有调用模型，也没有占用次数。</p>

    <StellaAlert v-if="failure" type="error" :title="failure.message" :description="failureDescription" closable />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { feedback, StellaAlert, StellaButton, StellaPopconfirm, StellaTooltip } from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { fallbackReasonLabel, regenerateSchedule, scheduleFailureSlotText, slotLabel, type WorldState } from '@/api/world'
import { settingsService, type ProviderConfig } from '@/api/settings'
import { aiProviderGate, failureReasonText } from '@/utils/providers'

/**
 * 伴侣主页「今天」卡片上的模型日程状态与「从现在开始重新生成」（N9 §7–§9，V1.1-PLAN §4.1、§4.2 D2）。
 * - 起点是当前时段的开头，当前时段与之后一起重写；已经结束的时段不变。服务端自己取时间，前端只做说明
 * - 使用中的供应商不存在、已停用或没选模型时禁用并说明，给去供应商页的入口；当天 3 次用完也禁用
 * - 不看 onboarding.provider_ready（V1.1.1 G7）：没通过「测试生成」只弱提示，按钮照常可点
 * - 失败时原计划不变；版本或日界变了就让父组件刷新
 * 后端还没给 regenerate_remaining 时整块不显示（字段缺省 = 后端未提供），不在前端猜。
 */
const props = defineProps<{ world: WorldState }>()
const emit = defineEmits<{ changed: [] }>()

const working = ref(false)
const failure = ref<RequestFailure | null>(null)
/** 网络失败时用同一个 operation_id 重发，不会多调一次模型；拿到确定结果后才换新的 */
let pendingOperation: string | null = null

/** undefined = 还没读到或读取失败，此时不拦，失败由后端的具体错误说明 */
const activeProvider = ref<ProviderConfig | null | undefined>(undefined)
const gate = computed(() => aiProviderGate(activeProvider.value))

onMounted(async () => {
  try {
    activeProvider.value = (await settingsService.getActiveProvider()).active
  } catch (error) {
    // 读不到供应商列表不该挡住按钮；记下来方便排查
    console.warn('ScheduleRegenerate: failed to read active provider, not gating the button', requestFailure(error))
  }
})

const supported = computed(() => typeof props.world.regenerate_remaining === 'number')

const currentSlot = computed(() => props.world.slot_definition.find(item => item.id === props.world.slot) ?? null)

const confirmTitle = computed(() => {
  const from = currentSlot.value ? `${slotLabel(currentSlot.value.id)}（${currentSlot.value.start}）` : '现在'
  return `从${from}开始重新安排，已经结束的时段不变，约定会保留。会调用一次模型，今天还能用 ${props.world.regenerate_remaining} 次。`
})

/**
 * D9：后端说没有可安排的时段（409 SCHEDULE_NOTHING_TO_REGENERATE）后禁用按钮。
 * 记住是哪一天、哪个时段、哪一版计划说的；到了下一个时段或计划变了就重新放开，交给后端再判断。
 */
const nothingLeftAt = ref<string | null>(null)
const worldKey = computed(() => `${props.world.day_key}:${props.world.slot}:${props.world.plan_revision ?? 0}`)
const nothingLeft = computed(() => nothingLeftAt.value === worldKey.value)
const NOTHING_LEFT_TEXT = '今天剩下的时段都已经开始或被占用'

const disabledReason = computed<string | null>(() => {
  if (gate.value.blocked) return gate.value.blocked
  if ((props.world.regenerate_remaining ?? 0) <= 0) return '今天重新生成的 3 次已经用完了'
  if (nothingLeft.value) return NOTHING_LEFT_TEXT
  return null
})

/** 用完次数时不再提示供应商，免得两条说明并列 */
const providerNote = computed(() => {
  if ((props.world.regenerate_remaining ?? 0) <= 0 || nothingLeft.value) return null
  return gate.value.blocked ?? gate.value.hint
})

const UNCHANGED = '原来的日程没有改动'

/**
 * 失败说明：时段定位（D9：details.slot 翻译成时段名）+ 后端给的具体原因（K6 的 details.reason 等）+ 文案提示。
 * 「原来的日程没有改动」只说一次：标题里已经有了就不再补（G10）。
 */
const failureDescription = computed(() => {
  if (!failure.value) return ''
  const parts = [scheduleFailureSlotText(failure.value.details), failureReasonText(failure.value), failure.value.hint]
  if (!failure.value.message.includes(UNCHANGED)) parts.push(UNCHANGED)
  const text = parts.filter(Boolean).map(part => String(part).replace(/。$/, '')).join('。')
  return text ? `${text}。` : ''
})

const sourceText = computed(() => {
  if (props.world.plan_source === 'model') return '今天的日程由模型生成'
  if (props.world.plan_source === 'seed_fallback') return '模型生成失败，已按规则抽取'
  return '今天的日程按规则抽取'
})

async function regenerate() {
  if (working.value) return
  working.value = true
  failure.value = null
  pendingOperation ??= crypto.randomUUID()
  try {
    await regenerateSchedule(props.world.role_id, {
      operation_id: pendingOperation,
      day_key: props.world.day_key,
      expected_plan_revision: props.world.plan_revision ?? 0
    })
    pendingOperation = null
    feedback.success('已经重新安排了')
    emit('changed')
  } catch (error) {
    if (isCanceled(error)) return
    const normalized = requestFailure(error)
    // 没拿到响应（网络中断）时保留 operation_id，下次点击按同一个请求重发
    if (normalized.status !== null) pendingOperation = null
    // D9：没有可安排的时段不是错误，禁用按钮并在下面说明，不弹红框
    if (normalized.code === 'SCHEDULE_NOTHING_TO_REGENERATE') {
      nothingLeftAt.value = worldKey.value
      return
    }
    failure.value = normalized
    if (['SCHEDULE_VERSION_CONFLICT', 'SCHEDULE_DAY_NOT_CURRENT', 'SCHEDULE_REGENERATE_LIMIT_REACHED'].includes(normalized.code)) emit('changed')
  } finally {
    working.value = false
  }
}
</script>

<style scoped>
.schedule-regenerate {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin-bottom: var(--spacing-md);
}

.schedule-regenerate__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.schedule-regenerate__source {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.schedule-regenerate__note {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-xs);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.schedule-regenerate__note.is-blocked {
  color: var(--color-warning);
}

.schedule-regenerate__trigger {
  display: inline-flex;
}
</style>
