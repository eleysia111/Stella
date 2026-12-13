<template>
  <StellaAlert
    v-if="show"
    type="info"
    :title="`你正在查看「${viewing.name}」的数据，她目前没有在运行。`"
  >
    <template v-if="activeName" #actions>
      <StellaButton size="sm" @click="back">回到{{ activeName }}</StellaButton>
    </template>
  </StellaAlert>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { StellaAlert, StellaButton, feedback } from '@/components/ui'
import { roleDisplay, useCompanionStore } from '@/stores/companion'

/** 伴侣区各页顶部的常驻提示（规划 §5.2）：只有后端明确给出运行中的伴侣且与查看中的不同才出现。 */
const route = useRoute()
const companionStore = useCompanionStore()

const show = computed(() => route.path.startsWith('/companion') && companionStore.isViewingOther)
/**
 * 名称来自角色注册表，不同 role_id 仍可能同名；
 * 同名时带上 role_id，否则会出现「正在查看白羽……回到白羽」这种自相矛盾的文案。
 */
const names = computed(() => {
  const viewingId = companionStore.viewingRoleId ?? ''
  const activeId = typeof companionStore.activeRoleId === 'string' ? companionStore.activeRoleId : ''
  const viewingName = roleDisplay(viewingId).name
  const activeName = activeId ? roleDisplay(activeId).name : ''
  const clash = activeName !== '' && viewingName === activeName
  return {
    viewing: clash ? `${viewingName}（${viewingId}）` : viewingName,
    active: clash ? `${activeName}（${activeId}）` : activeName
  }
})
const viewing = computed(() => ({ name: names.value.viewing }))
const activeName = computed(() => names.value.active)

function back() {
  if (!companionStore.viewActive()) {
    feedback.info('还不知道运行中的伴侣是谁，请在顶栏「当前伴侣」里选择。')
  }
}
</script>
