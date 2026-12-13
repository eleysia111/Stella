<template>
  <StellaGlassCard title="关于" padding="lg">
    <StellaSkeleton v-if="loading && !info" :rows="6" />
    <StellaInlineError v-else-if="error" :error="error" :retry="load" />
    <template v-else>
      <StellaKeyValue :items="items" :columns="2" />
      <p class="about__hint">报问题时，点「复制全部」把这些信息一起发给开发者。数据库路径只在本机使用。</p>
    </template>

    <template #footer>
      <StellaButton variant="text" :loading="loading" @click="load">刷新</StellaButton>
      <StellaButton variant="assist" :disabled="!info" @click="copyAll">复制全部</StellaButton>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaKeyValue,
  StellaSkeleton,
  feedback,
  type StellaKeyValueItem
} from '@/components/ui'
import { statusService, type SystemInfo } from '@/api/status'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useSystemStore } from '@/stores/system'
import { formatDuration } from '@/utils/time'
import { version as APP_VERSION } from '../../../package.json'

const systemStore = useSystemStore()
const info = ref<SystemInfo | null>(null)
const loading = ref(false)
const error = ref<RequestFailure | null>(null)

const items = computed<StellaKeyValueItem[]>(() => [
  { label: '应用版本', value: APP_VERSION, mono: true, copyable: true },
  { label: '后端版本', value: info.value?.apiVersion, mono: true, copyable: true },
  { label: 'Core 版本', value: info.value?.coreVersion, mono: true, copyable: true },
  { label: '运行时长', value: formatDuration(systemStore.stats?.uptime ?? null) },
  { label: '数据库路径', value: info.value?.databasePath, mono: true, copyable: true },
  { label: '运行中的伴侣', value: info.value?.roleId, mono: true, copyable: true }
])

async function load() {
  loading.value = true
  try {
    const [systemInfo] = await Promise.all([statusService.getSystemInfo(), systemStore.fetchStats()])
    info.value = systemInfo
    error.value = null
  } catch (cause) {
    error.value = requestFailure(cause)
  } finally {
    loading.value = false
  }
}

async function copyAll() {
  const text = items.value
    .map(item => `${item.label}: ${item.value === null || item.value === undefined || item.value === '' ? '—' : item.value}`)
    .join('\n')
  try {
    await navigator.clipboard.writeText(text)
    feedback.success('已复制全部信息')
  } catch (cause) {
    feedback.error(`复制失败：${cause instanceof Error ? cause.message : String(cause)}`)
  }
}

onMounted(load)
</script>

<style scoped>
.about__hint {
  margin: var(--spacing-lg) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
