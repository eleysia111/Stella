<template>
  <!-- 无界面：只负责推送桌面通知 -->
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { isTauri } from '@tauri-apps/api/core'
import { isSendPaused, sendPauseCause, wechatChannelService, type SendPauseCause } from '@/api/wechatChannel'
import { useLiveRefresh } from '@/composables/useLiveRefresh'
import { sendPauseNotice, shouldNotifySendPause } from '@/utils/sendPauseNotice'

/**
 * 微信发送暂停的桌面通知（G27，N8 K29 节）。挂在 App 外壳上，没有界面；只在桌面宿主里工作，
 * 浏览器和 fixture 环境什么都不做。状态跟着事件流的 channel.status_changed 和重连后的重读走，不轮询。
 * 页面上的醒目提示（SendPausedBanner）不依赖它：通知失败或用户没授权，提示照常显示。
 */
const inHost = isTauri()
let paused: boolean | null = null

async function notify(cause: SendPauseCause) {
  const notice = sendPauseNotice(cause)
  try {
    const plugin = await import('@tauri-apps/plugin-notification')
    let granted = await plugin.isPermissionGranted()
    if (!granted) granted = (await plugin.requestPermission()) === 'granted'
    if (granted) plugin.sendNotification({ title: notice.title, body: notice.body })
  } catch (error) {
    // 通知只是补充提醒，失败不影响页面提示；只记类型，便于排查
    console.warn('send pause notification failed:', error instanceof Error ? error.name : typeof error)
  }
}

async function check() {
  if (!inHost) return
  let current: boolean
  let cause: SendPauseCause
  try {
    const view = await wechatChannelService.status()
    current = isSendPaused(view)
    cause = sendPauseCause(view)
  } catch {
    // 读不到渠道状态（本地服务还没好、没有渠道）时保持原判断，下次事件再读
    return
  }
  if (shouldNotifySendPause(paused, current)) void notify(cause)
  paused = current
}

useLiveRefresh({ channel: check }, { debounceMs: 300 })
onMounted(() => void check())
</script>
