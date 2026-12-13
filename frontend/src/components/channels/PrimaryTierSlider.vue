<template>
  <section class="tier-slider" aria-label="最低关系">
    <div class="tier-slider__head">
      <p class="tier-slider__label">最低关系</p>
      <StellaBadge :text="TIER_LABELS[draftTier]" />
      <span v-if="saving" class="tier-slider__hint" aria-live="polite">正在保存……</span>
    </div>
    <div class="tier-slider__track">
      <StellaSlider
        :model-value="draft"
        :min="0"
        :max="RELATIONSHIP_TIERS.length - 1"
        :step="1"
        show-stops
        :marks="marks"
        :format-tooltip="value => TIER_LABELS[tierAt(value)]"
        :disabled="disabled || saving"
        ariaLabel="「这就是我」的最低关系"
        @update:model-value="value => (draft = value)"
        @change="commit"
      />
    </div>
    <p v-if="disabled && disabledReason" class="tier-slider__hint">{{ disabledReason }}</p>
    <template v-else>
      <p class="tier-slider__effect">{{ describeTier(draftTier, policies?.[draftTier]) }}</p>
      <p class="tier-slider__hint">这是最低关系。你们实际聊得越好，关系可以比它更近，但不会低于它。{{ deferred ? '和「这就是我」一起保存。' : '改了立即生效，不用重启渠道。' }}</p>
    </template>
    <StellaInlineError v-if="error" :error="error" />
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { StellaBadge, StellaInlineError, StellaSlider } from '@/components/ui'
import type { RequestFailure } from '@/api/response'
import { RELATIONSHIP_TIERS, type RelationshipTier, type TierPolicy } from '@/api/wechatChannel'
import { describeTier, TIER_LABELS, tierAt, tierIndex } from '@/utils/relationshipTier'

/**
 * 「这就是我」的最低关系等级（G20，D16）。五档对应 Core 的五个等级，默认「亲近」；
 * 拖动时只改草稿和说明，松手才交给父组件保存。没指定「这就是我」时禁用并说明原因。
 */
const props = defineProps<{
  modelValue: RelationshipTier | null | undefined
  policies?: Partial<Record<RelationshipTier, TierPolicy>> | null
  disabled?: boolean
  disabledReason?: string
  saving?: boolean
  error?: RequestFailure | null
  /** 指引里不单独保存，跟着「保存并开始监听」一起提交 */
  deferred?: boolean
}>()
const emit = defineEmits<{ change: [tier: RelationshipTier] }>()

const marks = Object.fromEntries(RELATIONSHIP_TIERS.map((tier, index) => [index, TIER_LABELS[tier]]))
const draft = ref(tierIndex(props.modelValue))
const draftTier = computed(() => tierAt(draft.value))

// 保存失败或别处改了设置时，草稿回到已保存的值
watch(() => props.modelValue, value => (draft.value = tierIndex(value)))

function commit(value: number) {
  const tier = tierAt(value)
  if (tier !== tierAt(tierIndex(props.modelValue))) emit('change', tier)
}
</script>

<style scoped>
.tier-slider {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.tier-slider__head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.tier-slider__label {
  margin: 0;
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

/* 两端的刻度文字居中在端点上，留出半个字宽免得被裁 */
.tier-slider__track {
  max-width: 480px;
  padding: 0 var(--spacing-md);
}

.tier-slider__effect {
  margin: 0;
  color: var(--color-text-secondary);
}

.tier-slider__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}
</style>
