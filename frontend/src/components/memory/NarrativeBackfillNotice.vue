<template>
  <div v-if="progress || pause" class="backfill-notice">
    <p v-if="progress" class="backfill-notice__line" role="status" aria-live="polite">{{ progress }}</p>
    <StellaAlert v-if="pause" type="warning" :title="pause.title" :description="pause.description">
      <template #actions>
        <StellaButton size="sm" variant="secondary" @click="router.push('/providers')">去供应商页</StellaButton>
      </template>
    </StellaAlert>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { StellaAlert, StellaButton } from '@/components/ui'
import { memoryService, type NarrativeBackfillStatus } from '@/api/memory'
import { backfillPauseText, backfillProgressText } from '@/utils/memoryPresentation'
import { useLiveRefresh } from '@/composables/useLiveRefresh'
import { useRoleContextStore } from '@/stores/roleContext'

/**
 * G34（K44）→ v1.2 G36（K47）：记忆页顶部的回填进度「已整理 21 / 66 条，Stella 开着时会继续整理，大约还要 25 分钟」，
 * 剩余时间按 rate_per_hour 估算（文案见 memoryPresentation.backfillProgressText）；
 * 回填因供应商 401 / 403 暂停时多一条提示和去供应商页的入口（`paused` 是目标契约字段，K47 尚未提供）。
 * 没有待整理的、还没读到、读失败时都不显示：这是辅助信息，失败不打扰正文（只在控制台记错误类型）。
 * 回填可能跑上几个小时，所以不放转圈图标（不做常驻循环动效），只有一行字。
 * 回填在后台空闲时慢慢跑、不一定发事件，所以除了 memory 事件，还在有待整理时每 60 秒重读一次；归零后停。
 */
const REFRESH_MS = 60_000

const router = useRouter()
const roleContextStore = useRoleContextStore()
const status = ref<NarrativeBackfillStatus | null>(null)
const remaining = computed(() => Math.max(0, status.value?.pending ?? 0))
const progress = computed(() => (status.value ? backfillProgressText(status.value) : null))
const pause = computed(() => backfillPauseText(status.value?.paused ?? null))
let timer: ReturnType<typeof setTimeout> | null = null
let controller: AbortController | null = null

async function load() {
  const roleId = roleContextStore.context?.role_id
  if (!roleId) {
    status.value = null
    return
  }
  controller?.abort()
  const current = (controller = new AbortController())
  try {
    status.value = await memoryService.getNarrativeStatus(roleId, current.signal)
  } catch (error) {
    if (current.signal.aborted) return
    status.value = null
    console.warn('narrative status read failed:', error instanceof Error ? error.name : typeof error)
  } finally {
    schedule()
  }
}

function schedule() {
  if (timer) clearTimeout(timer)
  timer = remaining.value > 0 ? setTimeout(() => void load(), REFRESH_MS) : null
}

useLiveRefresh({ memory: load })
watch(() => roleContextStore.context?.role_id, () => void load())
onMounted(() => void load())
onBeforeUnmount(() => {
  if (timer) clearTimeout(timer)
  controller?.abort()
})
</script>

<style scoped>
.backfill-notice {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.backfill-notice__line {
  margin: 0;
  color: var(--color-text-tertiary);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}
</style>
