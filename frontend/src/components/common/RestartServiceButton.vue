<template>
  <StellaButton :variant="variant" :size="size" :loading="systemStore.restartPhase === 'running'" @click="start">
    立即重启服务
  </StellaButton>

  <StellaModal
    :visible="visible"
    title="重启 Stella 服务"
    width="440px"
    @update:visible="close"
  >
    <div class="restart-dialog" aria-live="polite">
      <template v-if="systemStore.restartPhase === 'running'">
        <StellaSpinner size="lg" show-label :label="systemStore.restartJob?.stage_label || '正在提交重启请求'" />
        <p v-if="systemStore.restartEstimate !== null" class="restart-dialog__hint">
          大约需要 {{ systemStore.restartEstimate }} 秒，期间收到的消息会在重启后处理。
        </p>
      </template>

      <template v-else-if="systemStore.restartPhase === 'timeout'">
        <StellaAlert type="warning" title="重启仍在后台进行" description="等了很久还没有结束。稍后回到控制台刷新查看结果。" />
      </template>

      <template v-else-if="systemStore.restartPhase === 'failed'">
        <StellaInlineError :error="failure" :retry="start" />
        <p v-if="systemStore.restartJob?.stage_label" class="restart-dialog__hint">
          停在了「{{ systemStore.restartJob.stage_label }}」这一步。
        </p>
        <p v-if="systemStore.restartJob?.rolled_back === true" class="restart-dialog__hint">
          服务已回到重启前的状态，修改仍未生效。
        </p>
        <p v-else-if="systemStore.restartJob?.rolled_back === false" class="restart-dialog__hint">
          服务没有自动恢复，到诊断页查看健康状态。
        </p>
      </template>
    </div>

    <template #footer>
      <StellaButton :disabled="systemStore.restartPhase === 'running'" @click="close(false)">关闭</StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaInlineError,
  StellaModal,
  StellaSpinner,
  feedback,
  type StellaButtonVariant,
  type StellaSize
} from '@/components/ui'
import { ERROR_CODE_COPY, FALLBACK_COPY } from '@/api/errors'
import type { RequestFailure } from '@/api/response'
import { useSystemStore } from '@/stores/system'

/**
 * 「立即重启服务」按钮 + 进度弹窗（返工文档 N5 / R10）。
 * 控制台待处理、角色工作室、供应商中心共用；任务状态在 system store 里，同一时间只有一个。
 */
withDefaults(defineProps<{ variant?: StellaButtonVariant; size?: StellaSize }>(), { variant: 'primary', size: 'md' })

const systemStore = useSystemStore()
const visible = ref(false)

/** 任务失败（job.error）和请求失败（restartError）统一成 InlineError 的输入 */
const failure = computed<RequestFailure>(() => {
  if (systemStore.restartError) return systemStore.restartError
  const error = systemStore.restartJob?.error
  const code = error?.code ?? 'RESTART_FAILED'
  return {
    status: null,
    code,
    message: ERROR_CODE_COPY[code]?.message ?? error?.message ?? FALLBACK_COPY
  }
})

async function start() {
  if (systemStore.restartPhase !== 'failed') {
    const confirmed = await feedback.confirm({
      title: '重启 Stella 服务',
      message: '重启期间伴侣暂停回复，完成后未生效的修改会全部生效。',
      confirmText: '重启'
    })
    if (!confirmed) return
  }
  visible.value = true
  const phase = await systemStore.restart()
  if (phase === 'succeeded') {
    visible.value = false
    systemStore.resetRestart()
    feedback.success('服务已重启，修改已生效')
  }
}

function close(value: boolean) {
  if (value || systemStore.restartPhase === 'running') return
  visible.value = false
  systemStore.resetRestart()
}
</script>

<style scoped>
.restart-dialog {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-height: 64px;
}

.restart-dialog__hint {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
