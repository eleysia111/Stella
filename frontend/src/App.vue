<template>
  <!-- 桌面端：本地服务就绪前不渲染业务页面（请求还没有 origin 与密钥） -->
  <DesktopStartup v-if="host.phase === 'connecting' || host.phase === 'failed'" />
  <div v-else class="app-container">
    <Sidebar />
    <div class="main-content">
      <Header />
      <main class="page-content">
        <!-- G29 / D24：数据升级失败时渠道和角色数据都停着，所有页面顶部都提示 -->
        <DataUpgradeBanner class="page-banner" />
        <!-- G33 / K36：电脑上登录的微信不是伴侣的账号时渠道停着，所有页面顶部都提示 -->
        <AccountMismatchBanner class="page-banner" />
        <ViewingBanner class="page-banner" />
        <RouterView v-slot="{ Component }">
          <Transition name="fade" mode="out-in">
            <component :is="Component" :key="$route.path" />
          </Transition>
        </RouterView>
      </main>
    </div>
    <!-- G27 / K29：微信发送暂停时推送桌面通知（只在桌面宿主里工作，没有界面） -->
    <SendPauseNotifier />
    <!-- 开发者面板能手填 API Key，只在开发模式挂载；正式构建里 __STELLA_DEV__ 为 false，连同组件一起摇掉 -->
    <DevPanel v-if="SHOW_DEV_PANEL" />
  </div>
</template>

<script setup lang="ts">
import { defineAsyncComponent, onMounted } from 'vue'
import { RouterView } from 'vue-router'
import Sidebar from '@/components/common/Sidebar.vue'
import Header from '@/components/common/Header.vue'
import ViewingBanner from '@/components/common/ViewingBanner.vue'
import DataUpgradeBanner from '@/components/common/DataUpgradeBanner.vue'
import AccountMismatchBanner from '@/components/common/AccountMismatchBanner.vue'
import SendPauseNotifier from '@/components/common/SendPauseNotifier.vue'
import DesktopStartup from '@/components/desktop/DesktopStartup.vue'
import { useDesktopHostStore } from '@/stores/desktopHost'

const SHOW_DEV_PANEL = typeof __STELLA_DEV__ !== 'undefined' && __STELLA_DEV__
const DevPanel = SHOW_DEV_PANEL ? defineAsyncComponent(() => import('@/components/dev/DevPanel.vue')) : null

const host = useDesktopHostStore()
onMounted(() => {
  void host.init()
})
</script>

<style scoped>
.app-container {
  display: flex;
  height: 100vh;
  width: 100%;
  background-color: transparent;
}

.main-content {
  flex: 1;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.page-content {
  flex: 1;
  overflow-y: auto;
  padding: var(--spacing-lg);
}

.page-banner {
  margin-bottom: var(--spacing-lg);
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity var(--transition-normal) var(--easing-ease-out);
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>
