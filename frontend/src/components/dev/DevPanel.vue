<template>
  <div v-if="isOpen" class="dev-panel">
    <div class="dev-panel-header">
      <h3>开发者面板</h3>
      <StellaIconButton :icon="Close" label="关闭开发者面板" @click="close" />
    </div>

    <div class="dev-panel-body">
      <p class="dev-note">
        仅用于本地联调。API Key 与 role context 都不会持久化到 localStorage，
        正式运行时由 Tauri 宿主通过 IPC 注入。
      </p>

      <div class="form-group">
        <label>API Key（至少 32 字符）</label>
        <StellaInput
          v-model="apiKey"
          type="password"
          placeholder="输入后端启动时生成的 key"
          aria-label="API Key"
          class="mono-input"
        />
      </div>

      <div class="form-group">
        <label>role_id</label>
        <StellaInput
          v-model="roleInput"
          placeholder="例如 白羽"
          aria-label="role_id"
          class="mono-input"
        />
      </div>

      <div class="form-actions">
        <StellaButton @click="clearAll">清空</StellaButton>
        <StellaButton @click="testConnection">测试连接</StellaButton>
        <StellaButton variant="primary" @click="applyAll">应用</StellaButton>
      </div>

      <div class="status-line">
        当前上下文：<code>{{ roleContextStore.contextLabel }}</code>
      </div>

      <StellaAlert v-if="message" :key="message" :type="messageType" :title="message" />
    </div>
  </div>

  <div v-else class="dev-panel-trigger">
    <StellaButton variant="primary" size="sm" title="开发者面板" @click="open">DEV</StellaButton>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import axios from 'axios'
import { setApiKeyFromDesktopHost } from '@/api/client'
import { useRoleContextStore } from '@/stores/roleContext'
import { Close } from '@element-plus/icons-vue'
import { StellaAlert, StellaButton, StellaIconButton, StellaInput } from '@/components/ui'

const roleContextStore = useRoleContextStore()

const isOpen = ref(false)
const apiKey = ref('')
const roleInput = ref(roleContextStore.context?.role_id || '')
const message = ref('')
const messageType = ref<'success' | 'error'>('success')

function open() {
  isOpen.value = true
}
function close() {
  isOpen.value = false
  message.value = ''
}

function applyAll() {
  message.value = ''
  try {
    if (apiKey.value) {
      setApiKeyFromDesktopHost(apiKey.value.trim())
    }
    // D24：只按角色查看，没有范围
    if (roleInput.value.trim()) roleContextStore.setContext({ role_id: roleInput.value.trim() })
    message.value = '已应用'
    messageType.value = 'success'
  } catch (err: any) {
    message.value = err.message
    messageType.value = 'error'
  }
}

function clearAll() {
  apiKey.value = ''
  roleInput.value = ''
  roleContextStore.clearContext()
  message.value = '已清空 role context（API Key 需刷新页面后失效）'
  messageType.value = 'success'
}

async function testConnection() {
  message.value = ''
  try {
    const headers: Record<string, string> = {}
    if (apiKey.value.trim()) headers['X-API-Key'] = apiKey.value.trim()
    const response = await axios.get('/api/v1/status', { headers })
    const status = response.data?.data?.status ?? 'unknown'
    message.value = `连接成功，状态：${status}`
    messageType.value = 'success'
  } catch (err: any) {
    const detail = err.response?.data?.error?.message || err.message
    const code = err.response?.status
    message.value = `连接失败（${code ?? 'no response'}）：${detail}`
    messageType.value = 'error'
  }
}
</script>

<style scoped>
.dev-panel {
  position: fixed;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  width: 480px;
  max-width: calc(100vw - var(--spacing-2xl));
  background: var(--glass-bg-overlay);
  backdrop-filter: blur(var(--glass-blur));
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-lg);
  z-index: 9999;
}

.dev-panel-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: var(--spacing-md) var(--spacing-lg);
  border-bottom: 1px solid var(--glass-border);
}

.dev-panel-header h3 {
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-title);
}

.dev-panel-body {
  padding: var(--spacing-lg);
}

.dev-note {
  margin: 0 0 var(--spacing-lg);
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
  line-height: 1.6;
}

.form-group {
  margin-bottom: var(--spacing-md);
}

.form-group label {
  display: block;
  margin-bottom: var(--spacing-sm);
  color: var(--color-text-secondary);
  font-weight: var(--font-weight-medium);
  font-size: var(--font-size-small);
}

.mono-input :deep(.el-input__inner) {
  font-family: var(--font-family-mono);
}

.form-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
  margin-bottom: var(--spacing-md);
}

.status-line {
  color: var(--color-text-secondary);
  font-size: var(--font-size-small);
  margin-bottom: var(--spacing-md);
}

.status-line code {
  font-family: var(--font-family-mono);
  color: var(--color-primary-cyan);
}

.dev-panel-trigger {
  position: fixed;
  bottom: var(--spacing-xl);
  right: var(--spacing-xl);
  z-index: 9998;
}
</style>
