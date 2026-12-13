import { defineStore } from 'pinia'
import { ref, computed } from 'vue'

export const useAppStore = defineStore('app', () => {
  // 状态
  const isDarkMode = ref(true)
  const isLoading = ref(false)
  const apiUrl = ref('http://localhost:8765/api')

  // 计算属性
  const isDark = computed(() => isDarkMode.value)

  // 方法
  const toggleDarkMode = () => {
    isDarkMode.value = !isDarkMode.value
  }

  const setLoading = (loading: boolean) => {
    isLoading.value = loading
  }

  const setApiUrl = (url: string) => {
    apiUrl.value = url
  }

  return {
    isDarkMode,
    isLoading,
    apiUrl,
    isDark,
    toggleDarkMode,
    setLoading,
    setApiUrl
  }
})
