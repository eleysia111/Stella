<template>
  <StellaAlert v-if="systemStore.dataUpgradeFailed" type="error" title="数据升级没完成，微信回复已暂停" role="alert">
    <template #default>
      <p class="data-upgrade__text">
        这一版要把同一个人的私聊和群聊记忆合成一份。合并没有成功，已经整体退回，原来的数据都还在；
        在升级完成之前，微信不会收发消息，记忆、联系人这些页面也读不出来。
      </p>
      <p class="data-upgrade__text">重启 Stella 会自动再试一次。还是不行的话，到「诊断与日志」导出诊断包发给集成方。</p>
    </template>
    <template #actions>
      <RouteButton to="/diagnostics" size="sm" variant="secondary">诊断与日志</RouteButton>
    </template>
  </StellaAlert>
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { StellaAlert } from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import { useSystemStore } from '@/stores/system'

/**
 * G29（D24 §6.1）：数据升级失败时 fail-closed——渠道和后台任务都不启动，角色数据接口回 503。
 * 挂在页面顶部，任何页面都能看到；状态来自 GET /system/state 的 data_upgrade，不轮询。
 */
const systemStore = useSystemStore()

onMounted(() => {
  if (!systemStore.state && !systemStore.stateLoading) void systemStore.fetchState()
})
</script>

<style scoped>
.data-upgrade__text {
  margin: 0;
  line-height: var(--line-height-normal);
}

.data-upgrade__text + .data-upgrade__text {
  margin-top: var(--spacing-xs);
}
</style>
