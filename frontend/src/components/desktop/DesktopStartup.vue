<template>
  <div class="desktop-startup">
    <StellaGlassCard class="desktop-startup__card" padding="lg">
      <div class="desktop-startup__body">
      <template v-if="host.phase === 'connecting'">
        <StellaSpinner show-label label="正在启动本地服务" />
        <p class="desktop-startup__note">第一次启动需要解包运行环境，可能要十几秒。</p>
      </template>

      <template v-else-if="host.failure">
        <StellaAlert type="error" :title="hint.title" :description="host.failure.message" />

        <ol class="desktop-startup__actions">
          <li v-for="action in hint.actions" :key="action">{{ action }}</li>
        </ol>

        <div v-if="hint.showDataDir && host.dataDir" class="desktop-startup__dir">
          <span class="desktop-startup__label">数据目录</span>
          <StellaCodeBlock :code="host.dataDir" aria-label="数据目录" />
        </div>

        <p class="desktop-startup__code">错误码 {{ host.failure.code }}</p>

        <div class="desktop-startup__footer">
          <StellaButton :variant="hint.retryable ? 'primary' : 'secondary'" :loading="restarting" @click="restart">
            重新启动本地服务
          </StellaButton>
        </div>
      </template>
      </div>
    </StellaGlassCard>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { StellaAlert, StellaButton, StellaCodeBlock, StellaGlassCard, StellaSpinner } from '@/components/ui'
import { useDesktopHostStore } from '@/stores/desktopHost'
import { backendFailureHint } from '@/utils/backendErrors'

/**
 * 桌面端启动门（F14）：本地服务就绪前不渲染业务页面，失败时按稳定错误码给出恢复步骤。
 * 数据损坏类错误只引导用户处理数据目录，这里没有清库或改注册表的入口（N7 契约 §3）。
 */
const host = useDesktopHostStore()
const restarting = ref(false)

const hint = computed(() => backendFailureHint(host.failure?.code ?? ''))

async function restart() {
  restarting.value = true
  try {
    await host.restart()
  } finally {
    restarting.value = false
  }
}
</script>

<style scoped>
.desktop-startup {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100vh;
  padding: var(--spacing-xl);
}

.desktop-startup__card {
  width: min(560px, 100%);
}

.desktop-startup__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.desktop-startup__note,
.desktop-startup__code {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.desktop-startup__actions {
  margin: 0;
  padding-left: var(--spacing-xl);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.desktop-startup__dir {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.desktop-startup__label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.desktop-startup__footer {
  display: flex;
  justify-content: flex-end;
}
</style>
