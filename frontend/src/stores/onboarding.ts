import { defineStore } from 'pinia'
import { ref } from 'vue'

/**
 * 入门指引的本地显示状态（F-V2，V1.0.1 审计 §1.2）。
 *
 * 入门是否完成由后端 `/system/state` 的 onboarding.complete 决定，前端不改它；
 * 「重新查看」只是让控制台再显示一次入门页，不清数据、不写后端，退出或重启应用后恢复正常。
 */
export const useOnboardingStore = defineStore('onboarding', () => {
  const replaying = ref(false)

  function startReplay() {
    replaying.value = true
  }

  function stopReplay() {
    replaying.value = false
  }

  return { replaying, startReplay, stopReplay }
})
