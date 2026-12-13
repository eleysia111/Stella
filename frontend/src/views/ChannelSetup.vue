<template>
  <div class="setup">
    <header class="setup__header">
      <div>
        <h1 class="setup__title">连接微信</h1>
        <p class="setup__subtitle">把这台电脑上已登录的 Windows 微信接给 {{ companionName }}。全程不会替你给任何人发消息。</p>
      </div>
      <StellaButton variant="assist" size="sm" @click="openLogs">查看运行日志</StellaButton>
    </header>

    <StellaSkeleton v-if="booting" :rows="6" />
    <StellaInlineError v-else-if="bootError" :error="bootError" :retry="boot" />

    <template v-else-if="view">
      <StellaSteps :active="view.step === 'completed' ? 4 : uiStep" :steps="stepItems" aria-label="连接微信的步骤" @change="goBack" />

      <!-- 1 连接微信：检测、选账号、风险确认 -->
      <StellaGlassCard v-if="uiStep === 0" chip="1 确认本机微信" padding="lg">
        <div class="setup__card">
          <h2 class="setup__card-title">{{ riskOnly ? '风险说明需要重新确认' : '用这台电脑上已登录的微信' }}</h2>
          <p class="setup__text">
            Stella 读取本机 Windows 微信 4.x 的消息，并通过操作微信客户端发送回复。微信需要保持登录，电脑不能锁屏或休眠。
          </p>

          <template v-if="!riskOnly">
            <StellaAlert
              v-if="discoverFailure"
              type="error"
              :title="discoverFailure.message"
              :description="discoverDescription"
            />
            <ul class="setup__checks" aria-label="检测结果">
              <li v-for="check in checks" :key="check.key" class="setup__check">
                <StellaStatusLight :status="check.light" :label="check.label" />
                <StellaBadge :status="check.badge" :text="check.badgeText" />
              </li>
            </ul>

            <div v-if="discovered && discovered.account_candidates.length > 1" class="setup__field">
              <p class="setup__field-label">这台电脑上登录了不止一个微信，选一个给 {{ companionName }} 用</p>
              <StellaRadioGroup v-model="selectedAccount" :options="accountOptions" aria-label="微信账号" :disabled="busy" />
            </div>
            <p v-else-if="discovered && selectedAccountInfo" class="setup__text">
              使用账号：<strong>{{ selectedAccountInfo.label }}</strong> ··{{ selectedAccountInfo.last4 }}
            </p>
            <StellaAlert
              v-if="accountChanging"
              type="warning"
              title="换了微信账号"
              description="原账号的会话白名单、「这就是我」和风险确认都会清空，需要重新选择并确认。"
            />
          </template>
          <p v-else class="setup__text">
            账号 <strong>{{ settings?.account.label }}</strong> ··{{ settings?.account.last4 }}。风险说明已经更新到新版本，确认后才能继续使用。
          </p>

          <WechatRiskNotice
            v-if="discovered || riskOnly"
            v-model="riskChecked"
            :paragraphs="risk?.paragraphs ?? []"
            :version="risk?.text_version ?? ''"
            :acknowledged="riskValidFor(selectedAccount) ? settings?.risk_ack ?? null : null"
            :account-last4="settings?.account.last4"
            :reason="riskReason"
            :loading="riskLoading"
            :load-error="riskError"
            :disabled="busy"
            :error="riskNeeded && view.error?.reason_code === 'RISK_ACK_REQUIRED' ? '启用前需要确认这段说明' : ''"
            @reload="loadRisk"
          />

          <StellaInlineError v-if="stepFailure" :error="stepFailure" />

          <div class="setup__actions">
            <StellaButton v-if="!riskOnly" :variant="discovered ? 'secondary' : 'primary'" :loading="discovering" :disabled="saving" @click="discover">
              {{ discovered || discoverFailure ? '重新检测' : '开始检测' }}
            </StellaButton>
            <StellaButton
              v-if="discovered || riskOnly"
              variant="primary"
              :loading="saving"
              :disabled="!canLeaveAccount || discovering"
              @click="confirmAccount"
            >
              {{ riskOnly ? '确认并继续' : '下一步：选择会话' }}
            </StellaButton>
          </div>
          <p v-if="discovering" class="setup__hint" aria-live="polite">正在检测本机微信……</p>
        </div>
      </StellaGlassCard>

      <!-- 2 选择要回复的会话 -->
      <StellaGlassCard v-else-if="uiStep === 1" chip="2 选择要回复的会话" padding="lg">
        <div class="setup__card">
          <h2 class="setup__card-title">{{ companionName }}只回复你勾选的联系人和群</h2>
          <p class="setup__text">没勾选的会话，Stella 不读也不回。以后可以在「微信渠道」页修改。</p>
          <WechatConversationPicker
            v-model="allowDraft"
            :items="conversations"
            :loading="conversationsLoading"
            :error="conversationsError"
            :disabled="saving"
            @reload="loadConversations"
          />
          <StellaInlineError v-if="stepFailure" :error="stepFailure" />
          <div class="setup__actions">
            <StellaButton variant="ghost" :disabled="saving" @click="viewing = 0">上一步</StellaButton>
            <StellaButton variant="secondary" :disabled="conversationsLoading || saving" @click="loadConversations">重新读取</StellaButton>
            <StellaButton variant="primary" :loading="saving" :disabled="allowDraft.length === 0 || conversationsLoading || Boolean(conversationsError)" @click="saveAllowlist">
              下一步：指定你自己
            </StellaButton>
          </div>
          <p v-if="allowDraft.length === 0 && !conversationsLoading && conversations.length" class="setup__hint">一个都不选时不能继续。</p>
        </div>
      </StellaGlassCard>

      <!-- 3 这就是我 + 启用 -->
      <StellaGlassCard v-else-if="uiStep === 2" chip="3 这就是我" padding="lg">
        <div class="setup__card">
          <h2 class="setup__card-title">哪一个是你？</h2>
          <p class="setup__text">
            {{ companionName }}会把你当成最亲近的人，和你说好的约定才会进入她的日程。不指定的话照常聊天，但伴侣主页的日程卡片会一直提示「约定不会进入日程」。
          </p>
          <StellaEmpty
            v-if="privateAllowlist.length === 0"
            size="sm"
            title="白名单里没有联系人"
            description="群不能当主用户。可以回上一步勾一个联系人，或者稍后再说。"
          />
          <StellaRadioGroup
            v-else
            v-model="primaryDraft"
            :options="primaryOptions"
            aria-label="这就是我"
            :disabled="saving || job.running.value"
          />
          <p class="setup__hint">只能从上一步勾选的联系人里选；群不能当主用户。</p>
          <PrimaryTierSlider
            v-if="privateAllowlist.length"
            :model-value="tierDraft"
            :policies="settings?.relationship_tier_policies"
            deferred
            :disabled="!primaryDraft || saving || job.running.value"
            :disabled-reason="primaryDraft ? '' : '先在上面选出哪一个是你，再设最低关系。'"
            @change="tier => (tierDraft = tier)"
          />

          <StellaAlert
            v-if="activationFailure"
            type="error"
            :title="activationFailure.message"
            :description="activationFailure.hint || '渠道已回到本地模式，可以再试一次。'"
          />
          <StellaInlineError v-if="stepFailure" :error="stepFailure" />

          <div class="setup__actions">
            <StellaButton variant="ghost" :disabled="saving || job.running.value" @click="viewing = 1">上一步</StellaButton>
            <StellaButton variant="text" :loading="skipping" :disabled="saving || job.running.value" @click="savePrimary(true)">稍后再说</StellaButton>
            <StellaButton
              variant="primary"
              :loading="!skipping && (saving || job.running.value)"
              :disabled="view.step === 'primary_user' && !primaryDraft && privateAllowlist.length > 0"
              @click="savePrimary(false)"
            >
              {{ activationFailure ? '再试一次' : '保存并开始监听' }}
            </StellaButton>
          </div>
          <p v-if="job.running.value" class="setup__hint" aria-live="polite">{{ job.stage.value }}……第一次启动大约要 10 秒。</p>
        </div>
      </StellaGlassCard>

      <!-- 4 第一次对话 -->
      <StellaGlassCard v-else chip="4 第一次对话" padding="lg">
        <div class="setup__card">
          <h2 class="setup__card-title">用手机给「{{ firstTarget }}」的会话发一句话</h2>
          <p class="setup__text">
            用另一个微信号（比如你自己的手机）给白名单里的会话发消息，{{ companionName }}会正常回复。这里会实时显示「收到 → 已回复」。
          </p>
          <WechatFirstMessage
            :timeline="timeline"
            :progress="view.first_message"
            :error="view.error?.step === 'first_message' ? view.error.reason_code : null"
            :companion-name="companionName"
            :stream-state="liveEvents.state"
            :retrying="retrying"
            :retry-error="retryFailure"
            :retry-exhausted="retryExhausted"
            :restarting="restartingWait"
            @retry-reply="retryReply"
            @restart-wait="restartWait"
            @open-logs="openLogs"
            @open-channel="router.push('/channels/wechat')"
            @back-to-allowlist="viewing = 1"
          />
          <StellaAlert
            v-if="liveEvents.state === 'failed' || liveEvents.state === 'degraded'"
            type="warning"
            title="实时更新断开了"
            description="不会改用轮询读取消息。重新连接后会补上断开期间的事件。"
          />
          <div v-if="view.step === 'completed'" class="setup__done">
            <StellaBadge status="success" text="接入完成" />
            <div class="setup__actions">
              <StellaButton variant="secondary" @click="router.push('/channels/wechat')">微信渠道设置</StellaButton>
              <StellaButton variant="primary" @click="router.push('/companion/overview')">进入伴侣主页</StellaButton>
            </div>
          </div>
          <div v-else-if="liveEvents.state === 'failed' || liveEvents.state === 'degraded'" class="setup__actions">
            <StellaButton variant="secondary" @click="liveEvents.reconnect()">重新连接实时更新</StellaButton>
          </div>
          <p class="setup__hint">接入完成后，记忆、社交、心境、日程各页收到对应事件时只刷新受影响的数据。</p>
        </div>
      </StellaGlassCard>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaRadioGroup,
  StellaSkeleton,
  StellaStatusLight,
  StellaSteps,
  feedback,
  type StellaOptionValue,
  type StellaStep
} from '@/components/ui'
import PrimaryTierSlider from '@/components/channels/PrimaryTierSlider.vue'
import WechatConversationPicker from '@/components/channels/WechatConversationPicker.vue'
import WechatFirstMessage from '@/components/channels/WechatFirstMessage.vue'
import WechatRiskNotice from '@/components/channels/WechatRiskNotice.vue'
import { useChannelJob } from '@/components/channels/useChannelJob'
import {
  DEFAULT_MIN_TIER,
  wechatChannelService,
  type ChannelSettings,
  type ChannelSettingsPatch,
  type ConversationCandidate,
  type RelationshipTier,
  type DiscoverResult,
  type RiskText,
  type WizardStep,
  type WizardView
} from '@/api/wechatChannel'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { useCompanionStore, roleDisplay } from '@/stores/companion'
import { useRolesStore } from '@/stores/roles'
import { useLiveEventsStore } from '@/stores/liveEvents'
import { firstMessageTimeline } from '@/utils/channelEvents'

/**
 * 一条龙指引（v1.1 G4，N8 §5 状态机 + 第三稿 D1 / D3 / D4；交互稿 docs/design/v1.1-wireframes/1-onboarding.png）。
 *
 * - 步骤由后端按 wizard_id 保存的事实推出；wizard_id 写进 ?wizard=，刷新后从同一步继续，不依赖前端内存
 * - 界面四步：连接微信（discover / account / risk_ack）→ 选择会话 → 这就是我（primary_user / activate）→ 第一次对话
 * - 风险只在第一次、换账号或说明升级时勾（D4）；「这就是我」可以跳过（D1）；回复失败可重试（D3）
 * - 第一次对话的时间线来自事件流，不轮询；页面只在收到相关事件时重读 wizard
 */
const route = useRoute()
const router = useRouter()
const companionStore = useCompanionStore()
const liveEvents = useLiveEventsStore()
const job = useChannelJob()

const booting = ref(true)
const bootError = ref<RequestFailure | null>(null)
const view = ref<WizardView | null>(null)
const settings = ref<ChannelSettings | null>(null)
const risk = ref<RiskText | null>(null)
const riskLoading = ref(false)
const riskError = ref<RequestFailure | null>(null)
const discovered = ref<DiscoverResult | null>(null)
const discovering = ref(false)
const discoverFailure = ref<RequestFailure | null>(null)
const selectedAccount = ref<StellaOptionValue | undefined>(undefined)
const riskChecked = ref(false)
const conversations = ref<ConversationCandidate[]>([])
const conversationsLoading = ref(false)
const conversationsError = ref<RequestFailure | null>(null)
const allowDraft = ref<string[]>([])
const primaryDraft = ref<StellaOptionValue | undefined>(undefined)
const tierDraft = ref<RelationshipTier>(DEFAULT_MIN_TIER)
const saving = ref(false)
const skipping = ref(false)
const stepFailure = ref<RequestFailure | null>(null)
const retrying = ref(false)
const retryFailure = ref<RequestFailure | null>(null)
const retryExhausted = ref(false)
const restartingWait = ref(false)
/** 用户点回已完成的步骤时停在那一步；null 表示跟随后端推出的步骤 */
const viewing = ref<number | null>(route.query.change === 'account' ? 0 : null)

const companionName = computed(() => {
  const id = companionStore.activeRoleId
  return typeof id === 'string' ? roleDisplay(id).name || '伴侣' : '伴侣'
})
const wizardId = computed(() => view.value?.wizard_id ?? null)
const busy = computed(() => saving.value || discovering.value)

// ------------------------------------------------------------ 步骤
const STEP_TO_UI: Record<WizardStep, number> = {
  prepare: 0, discover: 0, account: 0, risk_ack: 0, allowlist: 1, primary_user: 2, activate: 2, first_message: 3, completed: 3
}
const derivedStep = computed(() => (view.value ? STEP_TO_UI[view.value.step] : 0))
const uiStep = computed(() => (viewing.value !== null && viewing.value < derivedStep.value ? viewing.value : derivedStep.value))
/** 只差风险确认（说明升级，D4）：第一步只显示风险说明 */
const riskOnly = computed(() => view.value?.step === 'risk_ack' && viewing.value === null)
const stepItems = computed<StellaStep[]>(() => {
  // 多账号待选只是提示，不算出错
  const error = view.value?.error
  const errorStep = error && error.reason_code !== 'WECHAT_ACCOUNT_SELECTION_REQUIRED' ? STEP_TO_UI[error.step] : -1
  return ['连接微信', '选择会话', '这就是我', '第一次对话'].map((title, index) => ({
    title,
    ...(index === errorStep && index === derivedStep.value ? { status: 'error' as const } : {})
  }))
})
function goBack(index: number) {
  viewing.value = index
  stepFailure.value = null
}
watch(derivedStep, () => {
  // 后端推进到新的一步时，回到跟随状态
  if (viewing.value !== null && viewing.value >= derivedStep.value) viewing.value = null
})

// ------------------------------------------------------------ 读取
async function refreshWizard() {
  if (!wizardId.value) return
  try {
    view.value = await wechatChannelService.getWizard(wizardId.value)
  } catch (error) {
    if (!isCanceled(error)) stepFailure.value = requestFailure(error)
  }
}
async function refreshSettings() {
  settings.value = await wechatChannelService.getSettings()
}
async function loadRisk() {
  riskLoading.value = true
  riskError.value = null
  try {
    risk.value = await wechatChannelService.riskText()
  } catch (error) {
    riskError.value = requestFailure(error)
  } finally {
    riskLoading.value = false
  }
}

async function boot() {
  booting.value = true
  bootError.value = null
  try {
    void companionStore.load()
    useRolesStore().ensureLoaded()
    const id = typeof route.query.wizard === 'string' ? route.query.wizard : null
    let current: WizardView | null = null
    if (id) {
      try {
        current = await wechatChannelService.getWizard(id)
      } catch (error) {
        if (requestFailure(error).status !== 404) throw error
      }
    }
    if (!current) {
      current = await wechatChannelService.createWizard()
      await router.replace({ query: { ...route.query, wizard: current.wizard_id } })
    }
    view.value = current
    await Promise.all([refreshSettings(), loadRisk()])
    selectedAccount.value = settings.value?.account.account_ref ?? undefined
    allowDraft.value = settings.value?.allowlist.map(item => item.conversation_ref) ?? []
    primaryDraft.value = settings.value?.primary_user?.conversation_ref ?? undefined
    tierDraft.value = settings.value?.primary_user_min_tier ?? DEFAULT_MIN_TIER
    if (uiStep.value === 1) void loadConversations()
  } catch (error) {
    bootError.value = requestFailure(error)
  } finally {
    booting.value = false
  }
}

// ------------------------------------------------------------ 1 检测、账号、风险
async function discover() {
  discovering.value = true
  discoverFailure.value = null
  stepFailure.value = null
  try {
    const result = await wechatChannelService.discover(wizardId.value)
    discovered.value = result
    const current = settings.value?.account.account_ref
    if (result.account_candidates.length === 1) selectedAccount.value = result.account_candidates[0].account_ref
    else if (!result.account_candidates.some(item => item.account_ref === current)) selectedAccount.value = undefined
  } catch (error) {
    discovered.value = null
    discoverFailure.value = requestFailure(error)
  } finally {
    discovering.value = false
    void refreshWizard()
  }
}

const accountOptions = computed(() => (discovered.value?.account_candidates ?? []).map(item => ({
  label: `${item.label} ··${item.last4}`, value: item.account_ref
})))
const selectedAccountInfo = computed(() => discovered.value?.account_candidates.find(item => item.account_ref === selectedAccount.value) ?? null)
const accountChanging = computed(() => Boolean(settings.value?.account.account_ref && selectedAccount.value && selectedAccount.value !== settings.value.account.account_ref))

function riskValidFor(account: StellaOptionValue | undefined) {
  const ack = settings.value?.risk_ack
  return Boolean(ack && risk.value && ack.version === risk.value.text_version && account && ack.account_ref === account)
}
const riskNeeded = computed(() => !riskValidFor(selectedAccount.value ?? settings.value?.account.account_ref ?? undefined))
const riskReason = computed(() => {
  const ack = settings.value?.risk_ack
  if (!ack) return ''
  if (accountChanging.value || (selectedAccount.value && ack.account_ref !== selectedAccount.value)) return '换了微信账号，需要为新账号再确认一次。'
  if (risk.value && ack.version !== risk.value.text_version) return '风险说明更新了，需要再确认一次。'
  return ''
})
const canLeaveAccount = computed(() => {
  if (riskOnly.value) return riskChecked.value
  return Boolean(discovered.value && selectedAccount.value) && (!riskNeeded.value || riskChecked.value)
})

const checks = computed(() => {
  const result = discovered.value
  const failure = discoverFailure.value
  const pass = { light: 'ok' as const, badge: 'success' as const, badgeText: '通过' }
  const wait = { light: 'unknown' as const, badge: 'info' as const, badgeText: '等待检测' }
  const fail = { light: 'error' as const, badge: 'error' as const, badgeText: '未通过' }
  const versionFailed = failure?.code === 'WECHAT_VERSION_UNSUPPORTED'
  const loginFailed = failure && ['WECHAT_NOT_RUNNING', 'WECHAT_NOT_LOGGED_IN', 'CHANNEL_BRIDGE_UNAVAILABLE'].includes(failure.code)
  return [
    {
      key: 'login',
      ...(result ? pass : loginFailed ? fail : wait),
      label: result ? `检测到微信 ${result.client_version}，已登录` : loginFailed ? '微信未运行或未登录' : '微信登录状态'
    },
    {
      key: 'version',
      ...(result ? pass : versionFailed ? fail : wait),
      label: versionFailed ? `微信版本 ${String(failure?.details?.client_version ?? '')} 不在已验证范围` : '版本在已验证范围（Windows 微信 4.x）'
    },
    {
      key: 'bridge',
      ...(result ? (result.uia_available && result.database_key_available ? pass : fail) : wait),
      label: '与 Stella 在同一个 Windows 用户下运行，能读取消息'
    }
  ]
})
const discoverDescription = computed(() => {
  const failure = discoverFailure.value
  if (!failure) return ''
  return `${failure.hint ?? ''} 错误码 ${failure.code}`.trim()
})

async function confirmAccount() {
  if (!wizardId.value) return
  stepFailure.value = null
  if (accountChanging.value && settings.value?.allowlist.length) {
    const ok = await feedback.confirm({
      title: '换一个微信账号？',
      message: '原账号的会话白名单、「这就是我」和风险确认都会清空，需要重新选择。历史消息和记忆不会删除。',
      confirmText: '换账号'
    })
    if (!ok) return
  }
  saving.value = true
  try {
    if (!riskOnly.value && selectedAccount.value !== settings.value?.account.account_ref) {
      settings.value = await wechatChannelService.patchSettings({ account_ref: String(selectedAccount.value) }, wizardId.value)
      allowDraft.value = []
      primaryDraft.value = undefined
    }
    if (riskNeeded.value && risk.value) {
      view.value = await wechatChannelService.acknowledgeRisk(wizardId.value, risk.value.text_version)
    }
    riskChecked.value = false
    await Promise.all([refreshSettings(), refreshWizard()])
    viewing.value = null
  } catch (error) {
    stepFailure.value = requestFailure(error)
    void refreshWizard()
  } finally {
    saving.value = false
  }
}

// ------------------------------------------------------------ 2 白名单
async function loadConversations() {
  const account = settings.value?.account.account_ref
  if (!account) return
  conversationsLoading.value = true
  conversationsError.value = null
  try {
    conversations.value = await wechatChannelService.conversations(account, wizardId.value)
    const known = new Set(conversations.value.map(item => item.conversation_ref))
    allowDraft.value = allowDraft.value.filter(item => known.has(item))
  } catch (error) {
    conversationsError.value = requestFailure(error)
  } finally {
    conversationsLoading.value = false
  }
}
watch(uiStep, step => {
  stepFailure.value = null
  if (step === 1 && conversations.value.length === 0) void loadConversations()
}, { immediate: false })

async function saveAllowlist() {
  stepFailure.value = null
  saving.value = true
  try {
    const chosen = new Set(allowDraft.value)
    const allowlist = conversations.value
      .filter(item => chosen.has(item.conversation_ref))
      .map(({ conversation_ref, kind, label }) => ({ conversation_ref, kind, label }))
    settings.value = await wechatChannelService.patchSettings({ allowlist }, wizardId.value)
    if (primaryDraft.value && !allowlist.some(item => item.conversation_ref === primaryDraft.value)) primaryDraft.value = undefined
    await refreshWizard()
    viewing.value = null
  } catch (error) {
    stepFailure.value = requestFailure(error)
    void refreshWizard()
  } finally {
    saving.value = false
  }
}

// ------------------------------------------------------------ 3 这就是我 + 启用
const privateAllowlist = computed(() => (settings.value?.allowlist ?? []).filter(item => item.kind === 'private'))
const primaryOptions = computed(() => privateAllowlist.value.map(item => ({ label: item.label, value: item.conversation_ref })))
const activationFailure = computed<RequestFailure | null>(() => {
  if (job.failure.value) return job.failure.value
  const error = view.value?.error
  if (error && error.step === 'activate') return requestFailure(Object.assign(new Error(error.reason_code), { code: error.reason_code }))
  return null
})

async function savePrimary(skip: boolean) {
  if (!wizardId.value) return
  stepFailure.value = null
  saving.value = true
  skipping.value = skip
  try {
    const refs = skip || !primaryDraft.value ? [] : [String(primaryDraft.value)]
    const current = settings.value?.primary_users ?? []
    const unchanged = !skip && refs.length === 1 && current.length === 1 && current[0] === refs[0]
    // G20：最低关系和主用户一起保存；跳过时不动它（D16：跳过时没有意义，但已保存的值保留）
    const patch: ChannelSettingsPatch = unchanged ? {} : { primary_users: refs }
    if (!skip && refs.length && tierDraft.value !== (settings.value?.primary_user_min_tier ?? DEFAULT_MIN_TIER)) {
      patch.primary_user_min_tier = tierDraft.value
    }
    if (Object.keys(patch).length) settings.value = await wechatChannelService.patchSettings(patch, wizardId.value)
    const id = wizardId.value
    saving.value = false
    await job.run(() => wechatChannelService.activate(id))
    await Promise.all([refreshWizard(), refreshSettings()])
    if (view.value && STEP_TO_UI[view.value.step] === 3) viewing.value = null
  } catch (error) {
    stepFailure.value = requestFailure(error)
    void refreshWizard()
  } finally {
    saving.value = false
    skipping.value = false
  }
}

// ------------------------------------------------------------ 4 第一次对话
const firstTarget = computed(() => {
  const s = settings.value
  if (s?.primary_user?.label) return s.primary_user.label
  return s?.allowlist.find(item => item.kind === 'private')?.label ?? s?.allowlist[0]?.label ?? '白名单里的会话'
})
/** 监听开启时间 = 期限往前推 10 分钟（N8 §5：10 分钟内收到入站即算通过） */
const listeningSince = computed(() => {
  const deadline = view.value?.first_message?.deadline
  return deadline ? new Date(Date.parse(deadline) - 10 * 60 * 1000).toISOString() : null
})
const timeline = computed(() => firstMessageTimeline(
  liveEvents.recent.filter(event => event.role_id === liveEvents.roleId),
  listeningSince.value
))

async function retryReply(failureId: string) {
  retrying.value = true
  retryFailure.value = null
  try {
    await wechatChannelService.retryReply(failureId)
    // 成功后事件流会发 wechat.reply_sent（retried:true），时间线随之更新
  } catch (error) {
    const failure = requestFailure(error)
    retryFailure.value = failure
    if (failure.code === 'REPLY_RETRY_LIMIT_REACHED' || failure.code === 'REPLY_RETRY_NOT_FOUND'
      || (failure.code === 'WECHAT_SEND_FAILED' && failure.details?.retryable === false)) {
      retryExhausted.value = true
    }
  } finally {
    retrying.value = false
  }
}

async function restartWait() {
  if (!wizardId.value) return
  restartingWait.value = true
  try {
    view.value = await wechatChannelService.restartFirstMessage(wizardId.value)
  } catch (error) {
    stepFailure.value = requestFailure(error)
  } finally {
    restartingWait.value = false
  }
}

function openLogs() {
  void router.push({ path: '/diagnostics', query: { tab: 'logs' } })
}

// ------------------------------------------------------------ 事件流：只在相关事件到达时重读 wizard
let unsubscribe: (() => void) | null = null
let refreshTimer: ReturnType<typeof setTimeout> | undefined
function scheduleRefresh() {
  clearTimeout(refreshTimer)
  refreshTimer = setTimeout(() => {
    void refreshWizard()
  }, 250)
}
watch(
  () => companionStore.activeRoleId,
  roleId => {
    unsubscribe?.()
    unsubscribe = null
    if (typeof roleId !== 'string') return
    unsubscribe = liveEvents.subscribe(roleId, {
      resources: ['channel', 'conversation', 'logs'],
      onEvent: event => {
        if (event.event === 'channel.status_changed' && settings.value) {
          settings.value = { ...settings.value, status: event.data.status as ChannelSettings['status'] }
        }
        if (event.event === 'wechat.reply_sent') {
          retryFailure.value = null
        }
        scheduleRefresh()
      },
      onResync: () => {
        void refreshWizard()
        void refreshSettings()
      }
    })
  },
  { immediate: true }
)

onMounted(boot)
onBeforeUnmount(() => {
  unsubscribe?.()
  clearTimeout(refreshTimer)
})
</script>

<style scoped>
.setup {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 880px;
}

.setup__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-lg);
}

.setup__title {
  margin: 0;
  font-size: var(--font-size-h2);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.setup__subtitle,
.setup__text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.setup__subtitle {
  margin-top: var(--spacing-xs);
}

.setup__card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.setup__card-title {
  margin: 0;
  font-size: var(--font-size-h4);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.setup__checks {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
}

.setup__check {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
}

.setup__check + .setup__check {
  border-top: 1px solid var(--color-border-light);
}

.setup__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.setup__field-label {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-primary);
}

.setup__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

.setup__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.setup__done {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}
</style>
