<template>
  <StellaGlassCard title="高级" padding="lg">
    <StellaSkeleton v-if="loading && !form" :rows="5" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="load" />
    <div v-else-if="form" class="advanced">
      <StellaAlert
        v-if="status === null"
        type="warning"
        title="服务没有返回各项是否生效"
        description="当前服务还不支持逐项报告设置状态，下面每一项都标为「状态未知」，保存后不一定会被使用。"
      />

      <StellaCollapse v-model="expanded" :items="SECTIONS">
        <template #advanced>
          <ul class="advanced__list">
            <li v-for="row in rows" :key="row.key" class="advanced__row">
              <div class="advanced__text">
                <span class="advanced__name">{{ row.name }}</span>
                <span class="advanced__description">{{ row.description }}</span>
              </div>

              <div class="advanced__control">
                <StellaSelect
                  v-if="row.key === 'logLevel'"
                  v-model="form.logLevel"
                  :options="LOG_LEVEL_OPTIONS"
                  aria-label="日志级别"
                  size="sm"
                  :disabled="saving"
                />
                <StellaInputNumber
                  v-else-if="row.key === 'cacheTTL'"
                  v-model="form.cacheTTL"
                  aria-label="缓存有效期（秒）"
                  :min="0"
                  :max="86400"
                  :step="60"
                  :error="ttlError"
                  :disabled="saving || !form.enableCache"
                />
                <StellaSwitch
                  v-else
                  v-model="form[row.key as BooleanKey]"
                  :label="form[row.key as BooleanKey] ? '开启' : '关闭'"
                  :disabled="saving"
                />
              </div>

              <div class="advanced__status">
                <StellaTooltip v-if="row.badge" :content="row.badge.tooltip">
                  <span class="advanced__badge" tabindex="0" :aria-label="`${row.badge.text}：${row.badge.tooltip}`">
                    <StellaBadge v-if="row.badge.status" :status="row.badge.status" :text="row.badge.text" />
                    <StellaBadge v-else tone="neutral" :text="row.badge.text" />
                  </span>
                </StellaTooltip>
              </div>
            </li>
          </ul>

          <StellaInlineError v-if="saveError" :error="saveError" />
          <div v-if="needsRestart" class="advanced__restart">
            <StellaAlert type="warning" title="已保存，部分设置重启服务后生效" />
            <RestartServiceButton size="sm" />
          </div>

          <div class="advanced__actions">
            <StellaButton variant="primary" :loading="saving" :disabled="!dirty" @click="save">保存</StellaButton>
            <StellaButton v-if="dirty" variant="text" :disabled="saving" @click="revert">撤销修改</StellaButton>
            <StellaButton variant="text" :disabled="saving || isDefault" @click="resetDefaults">恢复默认值</StellaButton>
          </div>
        </template>
      </StellaCollapse>
    </div>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCollapse,
  StellaGlassCard,
  StellaInlineError,
  StellaInputNumber,
  StellaSelect,
  StellaSkeleton,
  StellaSwitch,
  StellaTooltip,
  feedback,
  type StellaCollapseItem,
  type StellaStatus
} from '@/components/ui'
import RestartServiceButton from '@/components/common/RestartServiceButton.vue'
import {
  ADVANCED_DEFAULTS,
  ADVANCED_KEYS,
  settingsService,
  type AdvancedKey,
  type AdvancedSettings,
  type AdvancedStatus
} from '@/api/settings'
import { LOG_LEVEL_LABELS, type LogLevel } from '@/api/diagnostics'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useSystemStore } from '@/stores/system'

type BooleanKey = 'enableCache' | 'enableMetrics' | 'autoBackup'

const SECTIONS: StellaCollapseItem[] = [
  { name: 'advanced', title: '高级选项', description: '日志级别、缓存、指标收集、自动备份。一般不需要修改。' }
]

const FIELDS: Record<AdvancedKey, { name: string; description: string }> = {
  logLevel: { name: '日志级别', description: '低于这个级别的运行日志不记录' },
  enableCache: { name: '缓存', description: '缓存检索结果，减少重复计算' },
  cacheTTL: { name: '缓存有效期（秒）', description: '0–86400；关闭缓存时不可编辑' },
  enableMetrics: { name: '指标收集', description: '在本机记录请求耗时等指标，不会上传' },
  autoBackup: { name: '自动备份', description: '每天自动备份一次数据库' }
}

const LOG_LEVEL_OPTIONS = (Object.keys(LOG_LEVEL_LABELS) as LogLevel[]).map(value => ({ label: LOG_LEVEL_LABELS[value], value }))

const systemStore = useSystemStore()
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const saved = ref<AdvancedSettings | null>(null)
const form = ref<AdvancedSettings | null>(null)
const status = ref<AdvancedStatus>(null)
const expanded = ref<string[]>([])
const saving = ref(false)
const saveError = ref<RequestFailure | null>(null)
const needsRestart = ref(false)

const changedKeys = computed(() =>
  form.value && saved.value ? ADVANCED_KEYS.filter(key => form.value![key] !== saved.value![key]) : []
)
const dirty = computed(() => changedKeys.value.length > 0)
const isDefault = computed(() => Boolean(form.value) && ADVANCED_KEYS.every(key => form.value![key] === ADVANCED_DEFAULTS[key]))
const ttlError = computed(() => {
  const value = form.value?.cacheTTL
  return value === null || value === undefined || !Number.isInteger(value) || value < 0 || value > 86400 ? '0–86400 之间的整数' : ''
})

interface RowBadge {
  text: string
  tooltip: string
  status: StellaStatus | null
}

/** 已生效不标注；要重启的标「重启后生效」；服务不读取的标「未生效」（用户裁决：标注，不隐藏） */
function badgeFor(key: AdvancedKey): RowBadge | null {
  if (status.value === null) {
    return { text: '状态未知', tooltip: '服务没有说明这一项是否生效', status: null }
  }
  const item = status.value[key]
  if (!item) return { text: '状态未知', tooltip: '服务没有说明这一项是否生效', status: null }
  if (!item.supported) return { text: '未生效', tooltip: '当前版本的服务不会读取这一项', status: 'warning' }
  if (item.requires_restart) return { text: '重启后生效', tooltip: '已保存，重启服务后才会使用新值', status: 'info' }
  if (!item.applied) return { text: '未生效', tooltip: '服务还没有使用保存的值', status: 'warning' }
  return null
}

const rows = computed(() =>
  ADVANCED_KEYS.map(key => ({ key, ...FIELDS[key], badge: badgeFor(key) }))
)

async function load() {
  loading.value = true
  try {
    const snapshot = await settingsService.getPreferences()
    saved.value = { ...snapshot.advanced }
    form.value = { ...snapshot.advanced }
    status.value = snapshot.advancedStatus
    loadError.value = null
  } catch (error) {
    loadError.value = requestFailure(error)
  } finally {
    loading.value = false
  }
}

function revert() {
  if (saved.value) form.value = { ...saved.value }
  saveError.value = null
}

function resetDefaults() {
  form.value = { ...ADVANCED_DEFAULTS }
  feedback.info('已恢复默认值，保存后生效')
}

async function save() {
  if (!form.value || !dirty.value || ttlError.value) return
  saving.value = true
  saveError.value = null
  const patch = Object.fromEntries(changedKeys.value.map(key => [key, form.value![key]])) as Partial<AdvancedSettings>
  try {
    const result = await settingsService.saveAdvanced(patch)
    saved.value = { ...result.advanced }
    form.value = { ...result.advanced }
    status.value = result.advancedStatus
    needsRestart.value = result.outcome.requiresRestart === true
    if (needsRestart.value) void systemStore.fetchState()
    else feedback.success(result.outcome.applied === true ? '已保存并生效' : '已保存')
  } catch (error) {
    saveError.value = requestFailure(error)
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.advanced {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.advanced__list {
  display: flex;
  flex-direction: column;
  margin: 0 0 var(--spacing-lg);
  padding: 0;
  list-style: none;
}

.advanced__row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 220px 120px;
  align-items: center;
  gap: var(--spacing-lg);
  padding: var(--spacing-md) 0;
  border-bottom: 1px solid var(--color-border-light);
}

.advanced__row:last-child {
  border-bottom: none;
}

.advanced__text {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.advanced__name {
  color: var(--color-text-primary);
}

.advanced__description {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.advanced__status {
  display: flex;
  justify-content: flex-end;
}

.advanced__badge {
  display: inline-flex;
  border-radius: var(--radius-full);
}

.advanced__badge:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.advanced__restart {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-sm);
  margin-bottom: var(--spacing-lg);
}

.advanced__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
}
</style>
