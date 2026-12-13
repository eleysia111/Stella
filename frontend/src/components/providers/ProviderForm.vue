<template>
  <section class="provider-form" :aria-label="isNew ? '添加供应商' : `供应商：${provider?.name}`">
    <header class="provider-form__header">
      <div class="provider-form__title-row">
        <h2 class="provider-form__title">{{ isNew ? '添加供应商' : provider?.name }}</h2>
        <StellaBadge v-if="!isNew" :text="PROVIDER_KIND_LABELS[kind]" />
        <StellaBadge v-if="provider?.active" status="success" :text="`${PROVIDER_KIND_LABELS[kind]} · 使用中`" />
      </div>

      <!-- K19a：生图可以「不再使用」（没有使用中的生图供应商时画表情包不可用）；对话的使用中只能换，不能清空 -->
      <div v-if="!isNew && provider?.active && isImage" class="provider-form__header-actions">
        <StellaButton :loading="activating" @click="clearImageActive">不再使用</StellaButton>
      </div>
      <div v-if="!isNew && !provider?.active" class="provider-form__header-actions">
        <StellaTooltip v-if="activateBlocker" :content="activateBlocker">
          <!-- 禁用按钮不触发鼠标事件，Tooltip 挂在外层 span 上 -->
          <span class="provider-form__gated" tabindex="0">
            <StellaButton variant="primary" disabled>设为使用中</StellaButton>
          </span>
        </StellaTooltip>
        <StellaButton v-else variant="primary" :loading="activating" @click="activate">设为使用中</StellaButton>
      </div>
    </header>

    <template v-if="actionError">
      <StellaInlineError :error="actionError" />
      <p v-if="actionError.hint" class="provider-form__hint">{{ actionError.hint }}</p>
    </template>

    <!-- N12 §2：生图模型不能带参考图时可以用，但画不了表情包 -->
    <StellaAlert v-if="isImage && imageEditsUnsupported" type="warning" title="这个模型不能带参考图，画不了表情包" :description="IMAGE_EDITS_UNSUPPORTED_TEXT" />

    <!-- N12 §2：新建时先选类型，创建后不能改（改类型就新建一个） -->
    <div v-if="isNew" class="provider-form__field">
      <span class="provider-form__label">类型</span>
      <StellaRadioGroup v-model="kindValue" :options="kindOptions" aria-label="供应商类型" />
      <span class="provider-form__hint">{{ kindDescription }} 创建后不能改类型。</span>
    </div>

    <!-- 新建时先选预设：只预填名称、类型和地址；预设都是对话厂商 -->
    <div v-if="isNew && !isImage" class="provider-form__field">
      <span class="provider-form__label">预设</span>
      <StellaSelect
        :model-value="presetKey"
        :options="presetOptions"
        aria-label="预设"
        placeholder="选择一个常见厂商，或选「自定义」"
        @update:model-value="applyPreset"
      />
    </div>

    <form class="provider-form__fields" novalidate @submit.prevent="save">
      <div class="provider-form__field">
        <span class="provider-form__label">名称 <span class="provider-form__required">必填</span></span>
        <StellaInput v-model="form.name" aria-label="名称" :placeholder="isImage ? '例如：我的生图' : '例如：主力供应商'" :maxlength="80" :error="errors.name" />
      </div>

      <div v-if="!isImage" class="provider-form__field">
        <span class="provider-form__label">协议</span>
        <StellaSegmented v-model="typeValue" :options="PROVIDER_TYPE_OPTIONS" ariaLabel="协议" />
      </div>

      <div class="provider-form__field">
        <span class="provider-form__label">地址 <span class="provider-form__required">必填</span></span>
        <StellaInput v-model="form.endpoint" aria-label="地址" placeholder="https://api.example.com/v1" :error="errors.endpoint" />
        <span v-if="isImage" class="provider-form__hint">填到 <code>/v1</code> 为止。会请求 <code>/images/generations</code> 和 <code>/images/edits</code>。</span>
        <span v-else class="provider-form__hint">填到 <code>/v1</code> 为止，不要带 <code>/chat/completions</code>。</span>
      </div>

      <div class="provider-form__field">
        <span class="provider-form__label">
          API 密钥 <span v-if="keyRequired" class="provider-form__required">必填</span>
        </span>
        <StellaInput
          v-model="form.apiKey"
          type="password"
          aria-label="API 密钥"
          :placeholder="keyPlaceholder"
          :error="errors.apiKey"
        />
        <span class="provider-form__hint">密钥只保存在本机服务里，保存后不会再显示。</span>
      </div>

      <div class="provider-form__field">
        <span class="provider-form__label">模型</span>
        <div class="provider-form__inline">
          <StellaSelect
            v-model="modelValue"
            :options="modelOptions"
            allow-create
            clearable
            :loading="models.loading"
            aria-label="模型"
            placeholder="选择或手填模型名"
            empty-text="还没有获取模型，可以直接输入"
          />
          <StellaTooltip :content="probeBlocker" :disabled="!probeBlocker">
            <span class="provider-form__gated" :tabindex="probeBlocker ? 0 : undefined">
              <StellaButton :disabled="Boolean(probeBlocker)" :loading="models.loading" @click="fetchModels">获取模型</StellaButton>
            </span>
          </StellaTooltip>
        </div>
        <StellaInlineError v-if="models.failure" :error="models.failure" :retry="fetchModels" />
        <span v-else-if="models.fetched" class="provider-form__hint">获取到 {{ models.list.length }} 个模型。</span>
      </div>

      <div class="provider-form__field">
        <StellaSwitch v-model="form.enabled" label="启用" />
      </div>

      <div class="provider-form__field">
        <span class="provider-form__label">描述</span>
        <StellaTextarea v-model="form.description" aria-label="描述" placeholder="可空" :rows="2" :maxlength="400" />
      </div>

      <template v-if="saveError">
        <StellaInlineError :error="saveError" />
        <p v-if="saveError.hint" class="provider-form__hint">{{ saveError.hint }}</p>
      </template>

      <div class="provider-form__footer">
        <StellaButton variant="primary" native-type="submit" :loading="saving" :disabled="!isNew && !dirty">保存</StellaButton>
        <StellaButton v-if="isNew" variant="text" :disabled="saving" @click="emit('cancel')">取消</StellaButton>
        <StellaButton v-else variant="text" :disabled="!dirty || saving" @click="resetForm">还原修改</StellaButton>
        <span class="provider-form__spacer" />
        <template v-if="!isNew">
          <StellaTooltip v-if="provider?.active" content="使用中的供应商不能删除，先把其他供应商设为使用中">
            <span class="provider-form__gated" tabindex="0">
              <StellaButton variant="danger" disabled>删除</StellaButton>
            </span>
          </StellaTooltip>
          <StellaButton v-else variant="danger" :loading="deleting" @click="remove">删除</StellaButton>
        </template>
      </div>
    </form>

    <!--
      两种测试（F-V5）：没改过的已保存供应商用原接口（结果写进 last_tests 对应的那一项，D10）；
      新建或有改动时直接测表单里的配置（V1-B2），不保存、不写 last_tests。
    -->
    <!-- N12 §2 生图「测试生成一张」：只对已保存、没改动的生图供应商；结果三项分开显示，写进 last_tests.image -->
    <section v-if="isImage" class="provider-form__tests" aria-label="测试">
      <h3 class="provider-form__subtitle">测试生成一张</h3>
      <p class="provider-form__hint">用固定提示词画一张 256 × 256 的小图，再带着这张图按实际画图的尺寸（1024 × 1024）调一次 images/edits，确认两个接口都能用。测试会画两张图，产生少量费用。</p>
      <div class="provider-form__test-head">
        <StellaTooltip :content="imageTestBlocker" :disabled="!imageTestBlocker">
          <span class="provider-form__gated" :tabindex="imageTestBlocker ? 0 : undefined">
            <StellaButton :disabled="Boolean(imageTestBlocker)" :loading="imageTest.loading" @click="runImageTest">
              {{ imageShown ? '重新测试' : '测试生成一张' }}
            </StellaButton>
          </span>
        </StellaTooltip>
        <StellaStatusLight v-if="imageTest.loading" status="unknown" label="正在画两张小图，可能要几十秒…" />
        <StellaStatusLight v-else-if="!imageTest.result && imageShown" v-bind="lastImageLight" />
      </div>
      <ul class="provider-form__image-rows" aria-label="三项测试结果">
        <li v-for="row in imageRows" :key="row.key" class="provider-form__image-row">
          <span>{{ row.label }}</span>
          <StellaStatusLight :status="imageTest.loading ? 'unknown' : row.status" :label="imageTest.loading ? '测试中…' : row.text" />
        </li>
      </ul>
      <!-- D23：测试比实际画图快，免得「测试正常、画图超时」让人摸不着头脑 -->
      <p class="provider-form__hint">测试只带 1 张参考图，实际画图会带上形象卡的全部参考图（最多 4 张），会更慢，最长等 3 分钟。</p>
      <template v-if="imageTest.failure">
        <StellaInlineError :error="imageTest.failure" :retry="runImageTest" />
        <p v-if="failureNote(imageTest.failure)" class="provider-form__hint">{{ failureNote(imageTest.failure) }}</p>
      </template>
    </section>

    <section v-else class="provider-form__tests" aria-label="测试">
      <h3 class="provider-form__subtitle">测试</h3>
      <p v-if="testsDraft" class="provider-form__hint">测试的是表单里还没保存的配置，不会保存，也不会记为最近一次测试。</p>

      <div v-for="mode in TEST_MODES" :key="mode.key" class="provider-form__test">
        <div class="provider-form__test-head">
          <StellaTooltip :content="testBlocker(mode.key) || mode.description">
            <span class="provider-form__gated" :tabindex="testBlocker(mode.key) ? 0 : undefined">
              <StellaButton
                :disabled="Boolean(testBlocker(mode.key))"
                :loading="tests[mode.key].loading"
                @click="runTest(mode.key)"
              >
                {{ mode.label }}
              </StellaButton>
            </span>
          </StellaTooltip>
          <StellaStatusLight v-if="tests[mode.key].loading" status="unknown" label="测试中…" />
          <StellaStatusLight v-else-if="tests[mode.key].result" status="ok" :label="testResultText(tests[mode.key].result!, mode.key)" />
          <StellaStatusLight v-else-if="!tests[mode.key].failure" v-bind="lastOf(mode.key)" />
        </div>
        <p v-if="tests[mode.key].result && testsDraft" class="provider-form__hint provider-form__saved-hint">
          测试通过，配置还没保存。点「保存」后才会生效。
        </p>
        <template v-if="tests[mode.key].failure">
          <StellaInlineError :error="tests[mode.key].failure" :retry="() => runTest(mode.key)" />
          <p v-if="failureNote(tests[mode.key].failure!)" class="provider-form__hint">{{ failureNote(tests[mode.key].failure!) }}</p>
        </template>
      </div>
    </section>
  </section>
</template>

<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import {
  StellaBadge,
  StellaButton,
  StellaInlineError,
  StellaAlert,
  StellaInput,
  StellaRadioGroup,
  StellaSegmented,
  StellaSelect,
  StellaStatusLight,
  StellaSwitch,
  StellaTextarea,
  StellaTooltip,
  feedback,
  type StellaOption,
  type StellaOptionValue
} from '@/components/ui'
import {
  providerKindOf,
  settingsService,
  type ImageProviderTest,
  type ProviderConfig,
  type ProviderKind,
  type ProviderDraftTestInput,
  type ProviderPatch,
  type ProviderTestMode,
  type ProviderTestResult,
  type ProviderType
} from '@/api/settings'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useProvidersStore } from '@/stores/providers'
import {
  IMAGE_EDITS_UNSUPPORTED_TEXT,
  PROVIDER_KIND_LABELS,
  PROVIDER_KIND_OPTIONS,
  PROVIDER_PRESETS,
  PROVIDER_TYPE_OPTIONS,
  imageActivateBlocker,
  imageTestRows,
  lastTestSummary,
  newProviderId,
  testResultText,
  failureReasonText
} from '@/utils/providers'

/**
 * 右栏表单（规划 §5.9）。父组件按供应商 id 加 key，切换供应商时整块重建，测试结果不串。
 * 密钥只写不读：表单里的密钥框永远从空开始，留空提交时不带 apiKey 字段。
 */
const props = defineProps<{ provider: ProviderConfig | null }>()
const emit = defineEmits<{ saved: [id: string]; cancel: [] }>()

const store = useProvidersStore()
const isNew = computed(() => props.provider === null)

/** N12 §2：新建时选，已保存的按后端给的 kind，不能改 */
const kind = ref<ProviderKind>(providerKindOf(props.provider))
const isImage = computed(() => kind.value === 'image')
const kindOptions: StellaOption[] = PROVIDER_KIND_OPTIONS.map(option => ({ label: option.label, value: option.value }))
const kindValue = computed<StellaOptionValue>({
  get: () => kind.value,
  set: value => {
    kind.value = value === 'image' ? 'image' : 'chat'
    // 生图只支持 OpenAI 兼容；对话的预设不适用
    if (kind.value === 'image') {
      form.type = 'openai'
      presetKey.value = undefined
    }
  }
})
const kindDescription = computed(() => PROVIDER_KIND_OPTIONS.find(option => option.value === kind.value)?.description ?? '')

interface FormState {
  name: string
  type: ProviderType
  endpoint: string
  apiKey: string
  selected_model: string | null
  enabled: boolean
  description: string
}

function baseline(): FormState {
  const item = props.provider
  return {
    name: item?.name ?? '',
    type: item?.type ?? 'openai',
    endpoint: item?.endpoint ?? '',
    apiKey: '',
    selected_model: item?.selected_model ?? null,
    enabled: item?.enabled ?? true,
    description: item?.description ?? ''
  }
}

const form = reactive<FormState>(baseline())
const errors = reactive<{ name: string; endpoint: string; apiKey: string }>({ name: '', endpoint: '', apiKey: '' })
const presetKey = ref<string | undefined>(undefined)
const saving = ref(false)
const saveError = ref<RequestFailure | null>(null)
const activating = ref(false)
const deleting = ref(false)
const actionError = ref<RequestFailure | null>(null)

// Segmented / Select 的 v-model 是宽类型，这里收窄回表单字段
const typeValue = computed<StellaOptionValue>({
  get: () => form.type,
  set: value => { form.type = value === 'custom' ? 'custom' : 'openai' }
})
const modelValue = computed<StellaOptionValue | null>({
  get: () => form.selected_model,
  set: value => { form.selected_model = typeof value === 'string' && value.trim() ? value.trim() : null }
})

const presetOptions: StellaOption[] = PROVIDER_PRESETS.map(preset => ({ label: preset.label, value: preset.key }))

function applyPreset(value: unknown) {
  const preset = PROVIDER_PRESETS.find(item => item.key === value)
  if (!preset) return
  presetKey.value = preset.key
  form.name = preset.name
  form.type = preset.type
  form.endpoint = preset.endpoint
}

const dirty = computed(() => {
  const base = baseline()
  return form.apiKey !== '' || (Object.keys(base) as (keyof FormState)[]).some(key => key !== 'apiKey' && form[key] !== base[key])
})

/** 本机地址的服务（Ollama、LM Studio）通常不需要密钥 */
function isLoopback(endpoint: string) {
  try {
    return ['localhost', '127.0.0.1', '[::1]'].includes(new URL(endpoint).hostname)
  } catch {
    return false
  }
}

const keyRequired = computed(() => isNew.value && !isLoopback(form.endpoint))
const keyPlaceholder = computed(() => {
  if (props.provider?.apiKeyConfigured) return '已配置，留空则不修改'
  return isLoopback(form.endpoint) ? '本地服务通常不需要密钥' : 'sk-…'
})

function validate(): boolean {
  errors.name = form.name.trim() ? '' : '请填写名称'
  errors.endpoint = ''
  try {
    const url = new URL(form.endpoint.trim())
    if (!['http:', 'https:'].includes(url.protocol)) errors.endpoint = '地址要以 http:// 或 https:// 开头'
    else if (url.username || url.password || url.search || url.hash) errors.endpoint = '地址里不能带账号密码、查询参数或 #'
  } catch {
    errors.endpoint = form.endpoint.trim() ? '地址格式不对' : '请填写地址'
  }
  errors.apiKey = keyRequired.value && !form.apiKey.trim() ? '请填写 API 密钥' : ''
  return !errors.name && !errors.endpoint && !errors.apiKey
}

async function save() {
  if (!validate()) return
  saving.value = true
  saveError.value = null
  const fields = {
    name: form.name.trim(),
    type: form.type,
    endpoint: form.endpoint.trim(),
    selected_model: form.selected_model,
    enabled: form.enabled,
    description: form.description
  }
  const apiKey = form.apiKey.trim()
  try {
    if (isNew.value) {
      const id = newProviderId(fields.name)
      await store.create({ id, kind: kind.value, ...fields, ...(apiKey ? { apiKey } : {}) })
      feedback.success('供应商已添加')
      emit('saved', id)
      return
    }
    // 只提交改过的字段；密钥留空 = 不修改
    const base = baseline()
    const patch: ProviderPatch = Object.fromEntries(
      Object.entries(fields).filter(([key, value]) => value !== base[key as keyof FormState])
    )
    if (apiKey) patch.apiKey = apiKey
    await store.update(props.provider!.id, patch)
    form.apiKey = ''
    feedback.success('已保存')
    emit('saved', props.provider!.id)
  } catch (error) {
    saveError.value = requestFailure(error)
  } finally {
    saving.value = false
  }
}

function resetForm() {
  Object.assign(form, baseline())
  errors.name = errors.endpoint = errors.apiKey = ''
  saveError.value = null
}

// ---------------------------------------------------------------- 设为使用中 / 删除

const activateBlocker = computed(() => {
  const item = props.provider
  if (!item) return ''
  if (dirty.value) return '先保存修改'
  if (!item.enabled) return '先启用这个供应商'
  if (!item.selected_model) return '先选择模型并保存'
  if (isImage.value) return imageActivateBlocker(item.last_tests?.image)
  return ''
})

async function activate() {
  activating.value = true
  actionError.value = null
  try {
    const result = await store.activate(props.provider!.id)
    if (!result.requires_restart) feedback.success('已设为使用中')
  } catch (error) {
    actionError.value = requestFailure(error)
    // 失败多半是界面与后端状态不一致（例如在别处切换过），重新拉取列表对齐
    void store.refresh()
  } finally {
    activating.value = false
  }
}

async function clearImageActive() {
  const confirmed = await feedback.confirm({
    title: '不再使用这个生图供应商？',
    message: '之后没有使用中的生图供应商，「画一张」和「伴侣现画」都会不可用，直到你再设一个。',
    confirmText: '不再使用'
  })
  if (!confirmed) return
  activating.value = true
  actionError.value = null
  try {
    await store.clearActiveImage()
    feedback.success('已不再使用')
  } catch (error) {
    actionError.value = requestFailure(error)
    void store.refresh()
  } finally {
    activating.value = false
  }
}

async function remove() {
  const item = props.provider!
  const confirmed = await feedback.confirm({
    title: '删除供应商',
    message: `删除「${item.name}」后，它保存的密钥也会一起删除，不能恢复。`,
    danger: true
  })
  if (!confirmed) return
  deleting.value = true
  actionError.value = null
  try {
    await store.remove(item.id)
    // 删除后父页面按列表变化重新选中，这里不再发事件（组件此时已随列表卸载）
    feedback.success('供应商已删除')
  } catch (error) {
    actionError.value = requestFailure(error)
    void store.refresh()
  } finally {
    deleting.value = false
  }
}

// ---------------------------------------------------------------- 模型列表

const models = reactive<{ loading: boolean; list: string[]; fetched: boolean; failure: RequestFailure | null }>({
  loading: false, list: [], fetched: false, failure: null
})

const modelOptions = computed<StellaOption[]>(() => {
  const ids = new Set(models.list)
  if (form.selected_model) ids.add(form.selected_model)
  return [...ids].map(id => ({ label: id, value: id }))
})

/**
 * 地址、协议、密钥都没改时走已保存的配置（原接口）；否则用表单里的配置做 models 测试，
 * 结果里直接带模型列表（V1-B2），不需要先保存。
 */
const connectionChanged = computed(() =>
  isNew.value || form.endpoint.trim() !== props.provider!.endpoint || form.type !== props.provider!.type || form.apiKey.trim() !== ''
)
const probeBlocker = computed(() => draftBlocker('models'))

async function fetchModels() {
  if (connectionChanged.value && !validateConnection()) return
  models.loading = true
  models.failure = null
  try {
    const list = connectionChanged.value
      ? (await settingsService.testProviderDraft(draftInput('models'))).models ?? []
      : await settingsService.listProviderModels(props.provider!.id)
    models.list = list.map(item => item.id)
    models.fetched = true
  } catch (error) {
    models.failure = requestFailure(error)
  } finally {
    models.loading = false
  }
}

// ---------------------------------------------------------------- 两种测试

const TEST_MODES: { key: ProviderTestMode; label: string; description: string }[] = [
  { key: 'models', label: '测试连接', description: '只请求模型列表，不消耗额度' },
  { key: 'generation', label: '测试生成', description: '用选中的模型发一次极短的请求' }
]

type TestState = { loading: boolean; result: ProviderTestResult | null; failure: RequestFailure | null }

/** 新建或表单有改动时测草稿；没改过的已保存供应商仍走原接口 */
const testsDraft = computed(() => isNew.value || dirty.value)

/** 没填密钥时能不能沿用已保存的：只限编辑、已配置过密钥、且地址没改（V1-B2） */
const canReuseSavedKey = computed(() =>
  !isNew.value && Boolean(props.provider?.apiKeyConfigured) && form.endpoint.trim() === props.provider!.endpoint
)

function draftBlocker(mode: ProviderTestMode) {
  if (!isNew.value && !connectionChanged.value && mode === 'models') return ''
  if (!form.endpoint.trim()) return '先填写地址'
  if (!form.apiKey.trim() && !canReuseSavedKey.value && !isLoopback(form.endpoint)) {
    return isNew.value || !props.provider?.apiKeyConfigured ? '先填写 API 密钥' : '地址改了，需要重新填写 API 密钥'
  }
  if (mode === 'generation' && !form.selected_model) return '先选择或填写模型'
  return ''
}

function draftInput(mode: ProviderTestMode): ProviderDraftTestInput {
  const apiKey = form.apiKey.trim()
  return {
    mode,
    type: form.type,
    endpoint: form.endpoint.trim(),
    // 留空且能沿用时省略 apiKey；本地服务没有密钥时显式给空串
    ...(apiKey || !canReuseSavedKey.value ? { apiKey } : {}),
    selected_model: form.selected_model,
    provider_id: isNew.value ? null : props.provider!.id
  }
}

/** 测草稿前只校验连接相关的字段，名称可以之后再填 */
function validateConnection(): boolean {
  const ok = validate()
  errors.name = ''
  return ok || (!errors.endpoint && !errors.apiKey)
}
const tests = reactive<Record<ProviderTestMode, TestState>>({
  models: { loading: false, result: null, failure: null },
  generation: { loading: false, result: null, failure: null }
})

function testBlocker(mode: ProviderTestMode) {
  if (testsDraft.value) return draftBlocker(mode)
  if (mode === 'generation' && !props.provider?.selected_model) return '先选择模型并保存'
  return ''
}

/** 本次还没测过时，显示后端记录的这一种测试的最近一次结果（G11：两行各读 last_tests 里自己那一项） */
function lastOf(mode: ProviderTestMode) {
  const last = props.provider?.last_tests?.[mode]
  if (testsDraft.value) return { status: 'unknown' as const, label: '还没有测试这份配置' }
  if (!last) return { status: 'unknown' as const, label: '还没有测试过' }
  const summary = lastTestSummary(last)
  return { status: summary.status, label: `上次：${summary.label}`, detail: summary.detail }
}

async function runTest(mode: ProviderTestMode) {
  const draft = testsDraft.value
  if (draft && !validateConnection()) return
  const state = tests[mode]
  state.loading = true
  state.result = null
  state.failure = null
  try {
    if (draft) {
      const result = await settingsService.testProviderDraft(draftInput(mode))
      state.result = result
      // models 测试顺带带回模型列表，直接填进下拉框（V1-B2）
      if (mode === 'models' && result.models) {
        models.list = result.models.map(item => item.id)
        models.fetched = true
        models.failure = null
      }
    } else {
      state.result = await settingsService.testProvider(props.provider!.id, mode)
    }
  } catch (error) {
    state.failure = requestFailure(error)
  } finally {
    state.loading = false
    // 已保存的测试由后端写进 last_tests，刷新左栏的状态灯和这一行的「上次」；草稿测试不写，不用刷新
    if (!draft) void store.refresh()
  }
}

// ---------------------------------------------------------------- 生图测试（N12 §2）

const imageTest = reactive<{ loading: boolean; result: ImageProviderTest | null; failure: RequestFailure | null }>({
  loading: false, result: null, failure: null
})

/** 本次测的结果优先，其次后端记录的最近一次；表单有改动时不显示旧结果（配置指纹会变） */
const imageShown = computed<ImageProviderTest | null>(() => imageTest.result ?? (dirty.value ? null : props.provider?.last_tests?.image ?? null))
const imageRows = computed(() => imageTestRows(imageShown.value))
const imageEditsUnsupported = computed(() => Boolean(imageShown.value?.generations_ok && !imageShown.value.edits_ok))
const lastImageLight = computed(() => {
  const summary = lastTestSummary(props.provider?.last_tests?.image)
  return { status: summary.status, label: `上次：${summary.label}`, detail: summary.detail }
})

const imageTestBlocker = computed(() => {
  if (isNew.value) return '先保存，再测试'
  if (dirty.value) return '先保存修改，再测试'
  if (!props.provider?.selected_model) return '先填写模型并保存'
  return ''
})

async function runImageTest() {
  if (imageTestBlocker.value || imageTest.loading) return
  imageTest.loading = true
  imageTest.result = null
  imageTest.failure = null
  try {
    imageTest.result = await settingsService.testImageProvider(props.provider!.id)
  } catch (error) {
    imageTest.failure = requestFailure(error)
  } finally {
    imageTest.loading = false
    // 结果由后端写进 last_tests.image，刷新左栏状态灯和「设为使用中」的条件
    void store.refresh()
  }
}

function failureNote(failure: RequestFailure) {
  return [failureReasonText(failure), failure.hint].filter(Boolean).join('。')
}

defineExpose({ dirty })
</script>

<style scoped>
.provider-form__image-rows {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
}

.provider-form__image-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
}

.provider-form__image-row + .provider-form__image-row {
  border-top: 1px solid var(--color-border-light);
}

.provider-form {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 640px;
}

.provider-form__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-lg);
}

.provider-form__title-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  min-width: 0;
}

.provider-form__title {
  overflow: hidden;
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.provider-form__subtitle {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.provider-form__header-actions {
  display: flex;
  gap: var(--spacing-sm);
}

.provider-form__fields {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.provider-form__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.provider-form__label {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.provider-form__required {
  margin-left: var(--spacing-xs);
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-regular);
  color: var(--color-text-tertiary);
}

.provider-form__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.provider-form__hint code {
  font-family: var(--font-family-mono);
  color: var(--color-text-secondary);
}

.provider-form__inline {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.provider-form__inline > :first-child {
  flex: 1;
  min-width: 0;
}

.provider-form__gated {
  display: inline-flex;
  border-radius: var(--radius-full);
}

.provider-form__gated:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.provider-form__footer {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding-top: var(--spacing-sm);
}

.provider-form__spacer {
  flex: 1;
}

.provider-form__tests {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  padding-top: var(--spacing-lg);
  border-top: 1px solid var(--color-border-light);
}

.provider-form__test {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.provider-form__test-head {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}
</style>
