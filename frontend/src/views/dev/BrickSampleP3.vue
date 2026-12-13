<template>
  <span v-if="!applicable" class="brick-sample__na">不适用</span>

  <StellaSwitch
    v-else-if="brick === 'StellaSwitch'"
    v-model="on"
    label="自动整理记忆"
    :disabled="isDisabled"
    :loading="isLoading"
  />

  <StellaCheckbox
    v-else-if="brick === 'StellaCheckbox'"
    v-model="checks"
    :options="CHECK_OPTIONS"
    aria-label="显示层级"
    :disabled="isDisabled"
    :error="state === 'error' ? '至少选择一项' : undefined"
  />

  <StellaRadioGroup
    v-else-if="brick === 'StellaRadioGroup'"
    v-model="radio"
    :options="RADIO_OPTIONS"
    aria-label="语言"
    :disabled="isDisabled"
    :error="state === 'error' ? '请选择语言' : undefined"
  />

  <StellaSegmented
    v-else-if="brick === 'StellaSegmented'"
    v-model="segment"
    :options="SEGMENT_OPTIONS"
    ariaLabel="时间粒度"
    size="sm"
    :disabled="isDisabled"
  />

  <StellaSlider
    v-else-if="brick === 'StellaSlider'"
    v-model="slider"
    ariaLabel="节点亮度"
    :disabled="isDisabled"
  />

  <StellaTabs
    v-else-if="brick === 'StellaTabs'"
    v-model="tab"
    :tabs="state === 'disabled' ? TABS_DISABLED : TABS"
  />

  <StellaSteps
    v-else-if="brick === 'StellaSteps'"
    :active="stepActive"
    :steps="state === 'error' ? STEPS_ERROR : STEPS"
    @change="stepActive = $event"
  />

  <StellaStatusLight
    v-else-if="brick === 'StellaStatusLight'"
    :status="state === 'error' ? 'error' : state === 'disabled' ? 'offline' : 'ok'"
    :label="state === 'error' ? 'Core 未连接' : state === 'disabled' ? '离线' : '运行中'"
    :detail="state === 'error' ? '503' : ''"
  />

  <StellaKeyValue
    v-else-if="brick === 'StellaKeyValue'"
    :items="state === 'empty' ? KV_EMPTY : KV"
  />

  <StellaCollapse
    v-else-if="brick === 'StellaCollapse'"
    v-model="collapse"
    :items="state === 'disabled' ? COLLAPSE_DISABLED : COLLAPSE"
  >
    <template #advanced>日志级别、缓存、自动备份等选项放在这里。</template>
  </StellaCollapse>

  <StellaCodeBlock
    v-else-if="brick === 'StellaCodeBlock'"
    :code="state === 'empty' ? '' : CODE"
    language="json"
    max-height="120px"
  />

  <StellaTable
    v-else-if="brick === 'StellaTable'"
    :data="state === 'empty' || state === 'loading' ? [] : ROWS"
    :columns="COLUMNS"
    :loading="isLoading"
    row-key="id"
  />

  <StellaPagination
    v-else-if="brick === 'StellaPagination'"
    v-model:page="page"
    v-model:page-size="pageSize"
    :total="state === 'empty' ? 0 : 128"
    :disabled="isDisabled"
  />

  <StellaTooltip v-else-if="brick === 'StellaTooltip'" content="悬停 300ms 后出现">
    <StellaButton size="sm">悬停我</StellaButton>
  </StellaTooltip>

  <StellaPopover v-else-if="brick === 'StellaPopover'" title="溯源" trigger="click">
    <template #reference>
      <StellaButton size="sm">点击展开</StellaButton>
    </template>
    这条语义记忆来自 3 次情景合并。
  </StellaPopover>

  <StellaPopconfirm v-else-if="brick === 'StellaPopconfirm'" title="删除这一行？" danger @confirm="confirmed++">
    <StellaButton size="sm" variant="danger">删除（{{ confirmed }}）</StellaButton>
  </StellaPopconfirm>

  <StellaAlert
    v-else-if="brick === 'StellaAlert'"
    :type="state === 'error' ? 'error' : 'warning'"
    :title="state === 'error' ? '保存失败' : '高级设置尚未生效'"
    closable
  />

  <StellaInlineError
    v-else-if="brick === 'StellaInlineError'"
    :error="FAILURE"
    :retry="() => retried++"
  />

  <StellaSkeleton v-else-if="brick === 'StellaSkeleton'" :rows="2" :loading="true" />

  <StellaSpinner v-else-if="brick === 'StellaSpinner'" show-label />

  <StellaProgress
    v-else-if="brick === 'StellaProgress'"
    :value="state === 'error' ? 4 : 7"
    :max="12"
    label="打标签进度"
    :text="state === 'error' ? '已处理 4 / 12 张，3 张失败' : '已处理 7 / 12 张'"
    :status="state === 'error' ? 'error' : 'normal'"
  />

  <StellaSpeechBubble
    v-else-if="brick === 'StellaSpeechBubble'"
    text="今天也想和你多说几句话。"
    speaker="白羽的自述"
    source-label="模型生成"
  />

  <StellaUpload
    v-else-if="brick === 'StellaUpload'"
    v-model="uploadFile"
    accept=".sor,.stella,.zip"
    :max-size="10 * 1024 * 1024"
    :disabled="isDisabled"
    :loading="isLoading"
    :error="state === 'error' ? '上传失败，请重试' : ''"
  />

  <StellaCodeEditor
    v-else-if="brick === 'StellaCodeEditor'"
    v-model="editorText"
    language="yaml"
    height="120px"
    :readonly="isDisabled"
    :markers="state === 'error' ? EDITOR_MARKERS : []"
  />

  <StellaDropdown v-else-if="brick === 'StellaDropdown'" :items="DROPDOWN" :disabled="isDisabled" />

  <StellaChecklist v-else-if="brick === 'StellaChecklist'" :items="state === 'empty' ? [] : CHECKLIST">
    <template #action-provider>
      <StellaButton size="sm" variant="primary">去配置</StellaButton>
    </template>
  </StellaChecklist>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaCheckbox,
  StellaChecklist,
  StellaInlineError,
  StellaKeyValue,
  StellaCodeBlock,
  StellaCodeEditor,
  StellaCollapse,
  StellaDropdown,
  StellaUpload,
  StellaPagination,
  StellaPopconfirm,
  StellaPopover,
  StellaRadioGroup,
  StellaSegmented,
  StellaSkeleton,
  StellaSlider,
  StellaSpeechBubble,
  StellaProgress,
  StellaSpinner,
  StellaStatusLight,
  StellaSteps,
  StellaSwitch,
  StellaTable,
  StellaTabs,
  StellaTooltip,
  type StellaChecklistItem,
  type StellaKeyValueItem,
  type StellaOptionValue
} from '@/components/ui'
import type { RequestFailure } from '@/api/response'
import type { BrickName, BrickState } from './bricksCatalog'

const props = defineProps<{ brick: BrickName; state: BrickState }>()

/** 某一态对积木无意义时显示「不适用」；hover / focus 一律靠真实鼠标与 Tab 触发，这里只放可交互的默认样例 */
const NOT_APPLICABLE: Partial<Record<BrickName, BrickState[]>> = {
  StellaSwitch: ['error', 'empty'],
  StellaCheckbox: ['loading', 'empty'],
  StellaRadioGroup: ['loading', 'empty'],
  StellaSegmented: ['loading', 'error', 'empty'],
  StellaSlider: ['loading', 'error', 'empty'],
  StellaTabs: ['loading', 'error', 'empty'],
  StellaSteps: ['disabled', 'loading', 'empty'],
  StellaStatusLight: ['hover', 'focus', 'loading', 'empty'],
  StellaKeyValue: ['disabled', 'loading', 'error'],
  StellaCollapse: ['loading', 'error', 'empty'],
  StellaCodeBlock: ['hover', 'disabled', 'loading', 'error'],
  StellaTable: ['disabled', 'error'],
  StellaPagination: ['loading', 'error'],
  StellaTooltip: ['disabled', 'loading', 'error', 'empty'],
  StellaPopover: ['disabled', 'loading', 'error', 'empty'],
  StellaPopconfirm: ['disabled', 'loading', 'error', 'empty'],
  StellaAlert: ['hover', 'disabled', 'loading', 'empty'],
  StellaInlineError: ['default', 'hover', 'disabled', 'loading', 'empty'],
  StellaSkeleton: ['default', 'hover', 'focus', 'disabled', 'error', 'empty'],
  StellaSpinner: ['default', 'hover', 'focus', 'disabled', 'error', 'empty'],
  StellaProgress: ['hover', 'focus', 'disabled', 'loading', 'empty'],
  StellaSpeechBubble: ['hover', 'focus', 'disabled', 'loading', 'error', 'empty'],
  StellaChecklist: ['disabled', 'loading', 'error'],
  StellaCodeEditor: ['hover', 'loading', 'empty'],
  StellaDropdown: ['loading', 'error', 'empty']
}

const applicable = computed(() => !(NOT_APPLICABLE[props.brick] ?? []).includes(props.state))
const isDisabled = computed(() => props.state === 'disabled')
const isLoading = computed(() => props.state === 'loading')

const on = ref(true)
const checks = ref<StellaOptionValue[]>(['episodic'])
const radio = ref<StellaOptionValue>('zh')
const segment = ref<StellaOptionValue>('day')
const slider = ref(60)
const tab = ref('overview')
const stepActive = ref(1)
const page = ref(1)
const pageSize = ref(20)
const confirmed = ref(0)
const collapse = ref<string[]>([])
const retried = ref(0)
const uploadFile = ref<File | null>(null)
const editorText = ref(['rules: |', '  简短自然', '这一行没有冒号', ''].join('\n'))
const EDITOR_MARKERS = [{ line: 3, column: 1, severity: 'error' as const, message: '说话方式 YAML 语法错误' }]
const DROPDOWN = [
  { label: '导出 .sor', value: 'export' },
  { label: '删除', value: 'delete', danger: true }
]

const CHECK_OPTIONS = [
  { label: '情节', value: 'episodic' },
  { label: '语义', value: 'semantic' }
]
const RADIO_OPTIONS = [
  { label: '中文', value: 'zh' },
  { label: 'English', value: 'en' }
]
const SEGMENT_OPTIONS = [
  { label: '日', value: 'day' },
  { label: '周', value: 'week' },
  { label: '月', value: 'month' }
]
const TABS = [
  { label: '概览', name: 'overview' },
  { label: '日志', name: 'logs', badge: 3 }
]
const TABS_DISABLED = [
  { label: '概览', name: 'overview' },
  { label: '日志', name: 'logs', disabled: true }
]
const STEPS = [{ title: '基本信息' }, { title: '人设' }, { title: '确认' }]
const STEPS_ERROR = [{ title: '基本信息' }, { title: '人设', status: 'error' as const }, { title: '确认' }]
const KV: StellaKeyValueItem[] = [
  { label: '角色 ID', value: 'shiroha', mono: true, copyable: true },
  { label: '版本', value: '1.2.0' }
]
const KV_EMPTY: StellaKeyValueItem[] = [{ label: '最近导入', value: null }]
const COLLAPSE = [{ name: 'advanced', title: '高级选项', description: '默认折叠' }]
const COLLAPSE_DISABLED = [{ name: 'advanced', title: '高级选项', description: '当前不可展开', disabled: true }]
const CODE = JSON.stringify({ id: 108, stream: 'runtime', level: 'info', request_id: 'req-fixture-108' }, null, 2)
const COLUMNS = [
  { prop: 'name', label: '名称' },
  { prop: 'layer', label: '层级', width: 90 }
]
const ROWS = [
  { id: 1, name: '初次见面', layer: 'episodic' },
  { id: 2, name: '喜欢的茶', layer: 'semantic' }
]
const FAILURE: RequestFailure = {
  status: 503,
  code: 'CORE_UNAVAILABLE',
  message: 'Core 尚未连接，请检查非生产 API 服务。',
  requestId: 'req-7f3a2c'
}
const CHECKLIST: StellaChecklistItem[] = [
  { key: 'core', title: '连接 Core', status: 'done', description: '已连接 127.0.0.1:8765' },
  { key: 'provider', title: '配置模型供应商', status: 'current', description: '至少一个可用的供应商' },
  { key: 'role', title: '启用伴侣', status: 'blocked', blockedReason: '需要先完成第 2 步' }
]
</script>

<style scoped>
.brick-sample__na {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}
</style>
