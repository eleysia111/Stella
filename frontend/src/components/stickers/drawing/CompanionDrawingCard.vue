<template>
  <StellaGlassCard padding="lg" class="companion-draw">
    <template #header>
      <h3 class="companion-draw__title">伴侣现画</h3>
    </template>

    <StellaSkeleton v-if="!state" :rows="3" />
    <div v-else class="companion-draw__body">
      <div class="companion-draw__row">
        <div class="companion-draw__text">
          <p class="companion-draw__label">让{{ roleName }}自己画一张发给你</p>
          <p class="companion-draw__hint">
            {{ roleName }}觉得合适时会自己写画面描述、用形象卡画一张发给你，主动消息和回复都可能。每天最多 {{ state.daily_limit }} 张。
            文字先发，图画好再补上；画好的图存进表情库，标「AI 画的」。不满意的可以在表情墙删掉，删掉的那组情绪和场景不会再画。默认关闭。
          </p>
        </div>
        <StellaSwitch
          :model-value="state.enabled"
          label="开启"
          :disabled="!state.available || saving"
          :loading="saving"
          @update:model-value="value => save({ enabled: value })"
        />
      </div>

      <StellaAlert v-if="!state.available && reason" type="warning" :title="`现在不能开：${reason.text}`">
        <template #actions>
          <StellaButton size="sm" @click="goFix">{{ reason.action }}</StellaButton>
        </template>
      </StellaAlert>
      <StellaAlert v-if="failure" type="error" :title="failure.message" :description="failure.hint" />

      <div class="companion-draw__row">
        <div class="companion-draw__text">
          <p class="companion-draw__label">每天最多画</p>
          <p class="companion-draw__hint">今天已画 {{ state.drawn_today }} / {{ state.daily_limit }} 张。到上限后当天只从表情库里挑。按北京时间每天零点重新计数。</p>
        </div>
        <div class="companion-draw__limit">
          <StellaInputNumber
            :model-value="state.daily_limit"
            :min="DAILY_LIMIT_RANGE[0]"
            :max="DAILY_LIMIT_RANGE[1]"
            :precision="0"
            :disabled="saving"
            aria-label="每天最多画几张"
            @update:model-value="value => typeof value === 'number' && value !== state!.daily_limit && save({ daily_limit: value })"
          />
          <span class="companion-draw__hint">张</span>
        </div>
      </div>

      <div class="companion-draw__row">
        <div class="companion-draw__text">
          <p class="companion-draw__label">失败时</p>
          <p class="companion-draw__hint">画超过 2 分钟或失败，这次就不补图，文字已经发出，不重试。失败记在运行日志里。</p>
        </div>
        <span class="companion-draw__value">只发文字</span>
      </div>

      <!-- Q12：「不再选用」的组合列在这里，可以逐条解除 -->
      <section class="companion-draw__blocked" aria-label="不再选用的组合">
        <p class="companion-draw__label">不再选用的组合</p>
        <StellaInlineError v-if="blockedError" :error="blockedError" :retry="loadBlocked" />
        <p v-else-if="!blocked.length" class="companion-draw__hint">还没有。删掉{{ roleName }}画的表情后，那组情绪和场景会出现在这里，{{ roleName }}不会再画这一类；解除后又会画。</p>
        <ul v-else class="companion-draw__blocked-list">
          <li v-for="item in blocked" :key="`${item.emotion}/${item.scene}`" class="companion-draw__blocked-item">
            <span>{{ EMOTION_LABELS[item.emotion] ?? item.emotion }} · {{ SCENE_LABELS[item.scene] ?? item.scene }}</span>
            <span class="companion-draw__hint">{{ blockedAt(item.blocked_at) }} 删掉的</span>
            <StellaButton variant="text" size="sm" :loading="unblocking === key(item)" @click="unblock(item)">解除</StellaButton>
          </li>
        </ul>
      </section>
    </div>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  feedback,
  StellaAlert,
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaInputNumber,
  StellaSkeleton,
  StellaSwitch
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { EMOTION_LABELS, SCENE_LABELS } from '@/api/stickers'
import {
  DAILY_LIMIT_RANGE,
  stickerDrawingService,
  UNAVAILABLE_TEXT,
  type BlockedIntent,
  type CompanionDrawing
} from '@/api/stickerDrawing'
import { formatProjectDateTime } from '@/utils/time'

/**
 * 伴侣现画（G19d，N12 §5；Q11、Q12 → v1.1.6 G24，D22：她自己写提示词，主动消息和回复都可能画，文字先发、图后补，时限 120 秒）。开关默认关、每日上限 1–10（默认 3），显示今天已画几张；
 * available 为 false 时开关禁用并按 unavailable_reason 说明原因。「不再选用」的组合列出来，可以逐条解除。
 * 设置由父组件读取并下发（「画一张」也要用 available）；这里改完把新状态交回去。
 */
const props = defineProps<{ roleId: string; roleName: string; state: CompanionDrawing | null }>()
const emit = defineEmits<{ updated: [state: CompanionDrawing]; 'open-style': [] }>()

const router = useRouter()
const saving = ref(false)
const failure = ref<RequestFailure | null>(null)
const blocked = ref<BlockedIntent[]>([])
const blockedError = ref<RequestFailure | null>(null)
const unblocking = ref('')

const reason = computed(() => (props.state?.unavailable_reason ? UNAVAILABLE_TEXT[props.state.unavailable_reason] : null))
const key = (item: BlockedIntent) => `${item.emotion}/${item.scene}`
const blockedAt = (value: string) => {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '' : formatProjectDateTime(date, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
}

async function save(patch: Partial<Pick<CompanionDrawing, 'enabled' | 'daily_limit'>>) {
  const current = props.state
  if (!current) return
  saving.value = true
  failure.value = null
  try {
    emit('updated', await stickerDrawingService.saveDrawing(props.roleId, {
      enabled: patch.enabled ?? current.enabled,
      daily_limit: patch.daily_limit ?? current.daily_limit
    }))
    feedback.success(patch.enabled === undefined ? '已保存每日上限' : patch.enabled ? '已开启伴侣现画' : '已关闭伴侣现画')
  } catch (error) {
    // 开关和数字框都以 state 为准，失败时自然回到原值
    failure.value = requestFailure(error)
  } finally {
    saving.value = false
  }
}

async function loadBlocked() {
  try {
    blocked.value = await stickerDrawingService.listBlocked(props.roleId)
    blockedError.value = null
  } catch (error) {
    blockedError.value = requestFailure(error)
  }
}

async function unblock(item: BlockedIntent) {
  unblocking.value = key(item)
  try {
    await stickerDrawingService.unblock(props.roleId, item.emotion, item.scene)
    blocked.value = blocked.value.filter(entry => key(entry) !== key(item))
    feedback.success('已解除，以后又会为这组现画')
  } catch (error) {
    blockedError.value = requestFailure(error)
  } finally {
    unblocking.value = ''
  }
}

function goFix() {
  const target = reason.value?.to
  if (target) void router.push(target)
  else emit('open-style')
}

watch(() => props.roleId, loadBlocked, { immediate: true })

defineExpose({ reloadBlocked: loadBlocked })
</script>

<style scoped>
.companion-draw__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.companion-draw__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.companion-draw__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-lg);
  padding-bottom: var(--spacing-md);
  border-bottom: 1px solid var(--color-border-light);
}

.companion-draw__row > :last-child {
  flex-shrink: 0;
}

.companion-draw__text {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.companion-draw__label {
  margin: 0;
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.companion-draw__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.companion-draw__value {
  flex-shrink: 0;
  color: var(--color-text-secondary);
}

.companion-draw__limit {
  display: flex;
  flex-shrink: 0;
  align-items: center;
  gap: var(--spacing-xs);
}

.companion-draw__blocked {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.companion-draw__blocked-list {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
}

.companion-draw__blocked-item {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-xs) var(--spacing-md);
}

.companion-draw__blocked-item > :first-child {
  flex: 1;
}

.companion-draw__blocked-item + .companion-draw__blocked-item {
  border-top: 1px solid var(--color-border-light);
}
</style>
