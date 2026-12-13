<template>
  <StellaGlassCard title="连接" padding="lg">
    <StellaSkeleton v-if="loading && !form" :rows="5" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="load" />
    <form v-else-if="form" class="settings-form" novalidate @submit.prevent="save">
      <div class="settings-field">
        <span class="settings-field__label">后端地址</span>
        <StellaInput
          v-model="form.baseUrl"
          aria-label="后端地址"
          placeholder="http://127.0.0.1:8765"
          :error="errors.baseUrl"
          :disabled="saving"
        />
      </div>

      <div class="settings-form__row">
        <div class="settings-field">
          <span class="settings-field__label">请求超时（毫秒）</span>
          <StellaInputNumber
            v-model="form.timeout"
            aria-label="请求超时（毫秒）"
            :min="100"
            :max="120000"
            :step="1000"
            :error="errors.timeout"
            :disabled="saving"
          />
        </div>
        <div class="settings-field">
          <span class="settings-field__label">重试次数</span>
          <StellaInputNumber
            v-model="form.retryAttempts"
            aria-label="重试次数"
            :min="0"
            :max="10"
            :error="errors.retryAttempts"
            :disabled="saving"
          />
        </div>
      </div>

      <div class="settings-field">
        <span class="settings-field__label">API 密钥</span>
        <p class="settings-key">
          <span>由桌面宿主管理</span>
          <StellaBadge v-if="form.apiKeyConfigured === true" status="success" text="已配置" />
          <StellaBadge v-else-if="form.apiKeyConfigured === false" status="warning" text="未配置" />
          <StellaBadge v-else tone="neutral" text="未知" />
        </p>
        <p class="settings-field__hint">
          密钥只保存在桌面宿主进程里，这里不能查看或修改。{{ form.apiKeyConfigured === false ? '请重新启动桌面应用，让宿主重新注入密钥。' : '' }}
        </p>
      </div>

      <StellaInlineError v-if="saveError" :error="saveError" />
      <StellaAlert
        v-if="needsRestart"
        type="warning"
        title="已保存，重启服务后生效"
        description="新的连接设置要等本地服务重启后才会使用。"
      />
      <div v-if="needsRestart" class="settings-form__actions">
        <RestartServiceButton size="sm" />
      </div>

      <div class="settings-form__actions">
        <StellaButton variant="primary" native-type="submit" :loading="saving" :disabled="!dirty">保存</StellaButton>
        <StellaButton v-if="dirty" variant="text" :disabled="saving" @click="revert">撤销修改</StellaButton>
        <StellaButton :loading="testing" @click="test">测试连接</StellaButton>
      </div>

      <div v-if="testResult || testError" class="settings-test" aria-live="polite">
        <StellaInlineError v-if="testError" :error="testError" :retry="test" />
        <StellaStatusLight
          v-else-if="testResult"
          :status="testResult.status"
          :label="testResult.label"
          :detail="testResult.detail"
        />
        <p class="settings-field__hint">测试的是当前正在使用的本地服务；改了地址要先保存并重启才会切换。</p>
      </div>
    </form>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaInput,
  StellaInputNumber,
  StellaSkeleton,
  StellaStatusLight,
  feedback
} from '@/components/ui'
import RestartServiceButton from '@/components/common/RestartServiceButton.vue'
import { settingsService, type ConnectionSettings } from '@/api/settings'
import { statusService, type HealthStatus } from '@/api/status'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useSystemStore } from '@/stores/system'

type EditableField = 'baseUrl' | 'timeout' | 'retryAttempts'

const systemStore = useSystemStore()
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const saved = ref<ConnectionSettings | null>(null)
const form = ref<ConnectionSettings | null>(null)
const saving = ref(false)
const saveError = ref<RequestFailure | null>(null)
const needsRestart = ref(false)
const errors = reactive<Record<EditableField, string>>({ baseUrl: '', timeout: '', retryAttempts: '' })

const testing = ref(false)
const testResult = ref<{ status: HealthStatus; label: string; detail: string } | null>(null)
const testError = ref<RequestFailure | null>(null)

const dirty = computed(() => {
  if (!form.value || !saved.value) return false
  return (['baseUrl', 'timeout', 'retryAttempts'] as const).some(key => form.value![key] !== saved.value![key])
})

async function load() {
  loading.value = true
  try {
    const snapshot = await settingsService.getPreferences()
    saved.value = { ...snapshot.connection }
    form.value = { ...snapshot.connection }
    loadError.value = null
  } catch (error) {
    loadError.value = requestFailure(error)
  } finally {
    loading.value = false
  }
}

function revert() {
  if (saved.value) form.value = { ...saved.value }
  clearErrors()
}

function clearErrors() {
  errors.baseUrl = ''
  errors.timeout = ''
  errors.retryAttempts = ''
  saveError.value = null
}

/** 与后端 ApiPatch 的范围一致；最终以后端 422 为准 */
function validate(value: ConnectionSettings) {
  clearErrors()
  if (!/^https?:\/\/\S+$/.test(value.baseUrl.trim())) errors.baseUrl = '填写 http:// 或 https:// 开头的地址'
  if (!Number.isInteger(value.timeout) || value.timeout < 100 || value.timeout > 120000) errors.timeout = '100–120000 之间的整数'
  if (!Number.isInteger(value.retryAttempts) || value.retryAttempts < 0 || value.retryAttempts > 10) errors.retryAttempts = '0–10 之间的整数'
  return !errors.baseUrl && !errors.timeout && !errors.retryAttempts
}

const FIELD_FROM_SERVER: Record<string, EditableField> = {
  'api.baseUrl': 'baseUrl',
  'api.timeout': 'timeout',
  'api.retryAttempts': 'retryAttempts'
}

async function save() {
  if (!form.value || !dirty.value || !validate(form.value)) return
  saving.value = true
  try {
    const { connection, outcome } = await settingsService.saveConnection({
      baseUrl: form.value.baseUrl.trim(),
      timeout: form.value.timeout,
      retryAttempts: form.value.retryAttempts
    })
    saved.value = { ...connection, apiKeyConfigured: connection.apiKeyConfigured ?? saved.value?.apiKeyConfigured ?? null }
    form.value = { ...saved.value }
    needsRestart.value = outcome.requiresRestart === true
    if (needsRestart.value) void systemStore.fetchState()
    else feedback.success(outcome.applied === true ? '已保存并生效' : '已保存')
  } catch (error) {
    const failure = requestFailure(error)
    const field = typeof failure.details?.field === 'string' ? FIELD_FROM_SERVER[failure.details.field] : undefined
    if (field) errors[field] = failure.message
    saveError.value = failure
  } finally {
    saving.value = false
  }
}

const HEALTH_TEXT: Record<HealthStatus, string> = {
  ok: '可以连接',
  warn: '可以连接，但服务报告了问题',
  error: '服务报告故障',
  offline: '服务未启用',
  unknown: '可以连接，服务状态未知'
}

async function test() {
  testing.value = true
  testError.value = null
  testResult.value = null
  const started = performance.now()
  try {
    const health = await statusService.getHealth()
    const latency = Math.round(performance.now() - started)
    const api = health.api
    const status = api?.status ?? 'unknown'
    testResult.value = {
      status,
      label: HEALTH_TEXT[status],
      detail: [`${latency} ms`, api?.message].filter(Boolean).join(' · ')
    }
  } catch (error) {
    testError.value = requestFailure(error)
  } finally {
    testing.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.settings-form {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 640px;
}

.settings-form__row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-lg);
}

.settings-form__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.settings-field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.settings-field__label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.settings-field__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.settings-key {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  color: var(--color-text-primary);
}

.settings-test {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}
</style>
