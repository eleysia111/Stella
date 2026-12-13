<template>
  <div class="settings-page">
    <StellaTabs v-model="activeTab" :tabs="TABS" lazy>
      <template #connection><SettingsConnection /></template>
      <template #data>
        <div class="settings-page__stack">
          <SettingsBackups />
          <SettingsDataImport />
        </div>
      </template>
      <template #advanced><SettingsAdvanced /></template>
      <template #about>
        <div class="settings-page__stack">
          <SettingsAbout />
          <SettingsOnboarding />
        </div>
      </template>
    </StellaTabs>
  </div>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { StellaTabs, type StellaTab } from '@/components/ui'
import SettingsAbout from '@/components/settings/SettingsAbout.vue'
import SettingsAdvanced from '@/components/settings/SettingsAdvanced.vue'
import SettingsBackups from '@/components/settings/SettingsBackups.vue'
import SettingsConnection from '@/components/settings/SettingsConnection.vue'
import SettingsDataImport from '@/components/settings/SettingsDataImport.vue'
import SettingsOnboarding from '@/components/settings/SettingsOnboarding.vue'

/**
 * 设置（规划 §5.7）。供应商不在这里，归供应商中心 /providers（§5.9）。
 * 当前 Tab 写进 ?tab=，控制台等处可以直接链接到某一页。
 */
const TABS: StellaTab[] = [
  { label: '连接', name: 'connection' },
  { label: '数据与备份', name: 'data' },
  { label: '高级', name: 'advanced' },
  { label: '关于', name: 'about' }
]

const route = useRoute()
const router = useRouter()

const fromQuery = (value: unknown) => (TABS.some(tab => tab.name === value) ? String(value) : 'connection')
const activeTab = ref(fromQuery(route.query.tab))

watch(activeTab, tab => {
  if (route.query.tab !== tab) void router.replace({ query: { ...route.query, tab } })
})
watch(() => route.query.tab, tab => {
  activeTab.value = fromQuery(tab)
})
</script>

<style scoped>
.settings-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.settings-page__stack {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}
</style>
