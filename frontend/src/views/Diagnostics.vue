<template>
  <div class="diagnostics-page">
    <StellaTabs v-model="activeTab" :tabs="TABS" lazy>
      <template #health><DiagnosticsHealth /></template>
      <template #check><DiagnosticsSelfCheck /></template>
      <template #logs><DiagnosticsLogs :active="activeTab === 'logs'" /></template>
      <template #export><DiagnosticsExport /></template>
    </StellaTabs>
  </div>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { StellaTabs, type StellaTab } from '@/components/ui'
import DiagnosticsExport from '@/components/diagnostics/DiagnosticsExport.vue'
import DiagnosticsHealth from '@/components/diagnostics/DiagnosticsHealth.vue'
import DiagnosticsLogs from '@/components/diagnostics/DiagnosticsLogs.vue'
import DiagnosticsSelfCheck from '@/components/diagnostics/DiagnosticsSelfCheck.vue'

/**
 * 诊断与日志（规划 §5.8，整页重写）。健康（R4）、自检、日志（N6 实时 + 分页）、导出。
 * 当前 Tab 写进 ?tab=，控制台「查看全部」等处可以直接链接到日志。
 */
const TABS: StellaTab[] = [
  { label: '健康', name: 'health' },
  { label: '自检', name: 'check' },
  { label: '日志', name: 'logs' },
  { label: '导出', name: 'export' }
]

const route = useRoute()
const router = useRouter()

const fromQuery = (value: unknown) => (TABS.some(tab => tab.name === value) ? String(value) : 'health')
const activeTab = ref(fromQuery(route.query.tab))

watch(activeTab, tab => {
  if (route.query.tab !== tab) void router.replace({ query: { ...route.query, tab } })
})
watch(() => route.query.tab, tab => {
  activeTab.value = fromQuery(tab)
})
</script>

<style scoped>
.diagnostics-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}
</style>
