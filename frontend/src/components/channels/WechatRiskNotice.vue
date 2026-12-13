<template>
  <section class="risk" :class="{ 'is-error': Boolean(error) }" aria-labelledby="wechat-risk-title">
    <h3 id="wechat-risk-title" class="risk__title">账号风险，请先读完</h3>
    <StellaSkeleton v-if="loading" :rows="3" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="() => emit('reload')" />
    <template v-else>
      <!-- N8 §8：启用前原样显示风险说明，不改写、不摘要 -->
      <ol class="risk__list">
        <li v-for="(paragraph, index) in paragraphs" :key="index">{{ paragraph }}</li>
      </ol>
      <p class="risk__version">说明版本 {{ version }}</p>
    </template>

    <p v-if="acknowledged" class="risk__done">
      已在 {{ acknowledgedAt }} 为账号 ··{{ accountLast4 }} 确认过。换微信账号或说明更新时才需要再确认。
    </p>
    <template v-else>
      <p v-if="reason" class="risk__reason">{{ reason }}</p>
      <StellaCheckbox
        :model-value="modelValue"
        label="我已读完并了解风险，继续连接"
        :disabled="disabled || loading || Boolean(loadError)"
        :error="error || undefined"
        @update:model-value="value => emit('update:modelValue', value === true)"
      />
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { StellaCheckbox, StellaInlineError, StellaSkeleton } from '@/components/ui'
import type { RiskAck } from '@/api/wechatChannel'
import { formatProjectDateTime } from '@/utils/time'

/**
 * 风险说明（N8 §8）与确认（§5 risk_ack，第三稿 D4）。
 * 只在第一次、换了微信账号、或说明版本升级时要求勾选；已确认时只显示确认记录。
 */
const props = withDefaults(defineProps<{
  paragraphs: string[]
  version: string
  modelValue: boolean
  /** 当前账号、当前版本下的有效确认；为 null 时需要勾选 */
  acknowledged: RiskAck | null
  accountLast4?: string | null
  /** 需要重新确认的原因（换账号 / 文案升级） */
  reason?: string
  loading?: boolean
  loadError?: unknown
  disabled?: boolean
  error?: string
}>(), { accountLast4: null, reason: '', loading: false, disabled: false, error: '' })

const emit = defineEmits<{ 'update:modelValue': [value: boolean]; reload: [] }>()

const acknowledgedAt = computed(() => (props.acknowledged
  ? formatProjectDateTime(new Date(props.acknowledged.acknowledged_at), { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
  : ''))
</script>

<style scoped>
.risk {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding: var(--spacing-md) var(--spacing-lg);
  border: 1px solid color-mix(in srgb, var(--color-warning) 45%, transparent);
  border-radius: var(--radius-md);
  background: color-mix(in srgb, var(--color-warning) 6%, var(--color-bg-primary));
}

.risk.is-error {
  border-color: var(--color-error);
}

.risk__title {
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-warning);
}

.risk__list {
  margin: 0;
  padding-left: var(--spacing-lg);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.risk__version,
.risk__done,
.risk__reason {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.risk__reason {
  color: var(--color-warning);
  font-weight: var(--font-weight-medium);
}
</style>
