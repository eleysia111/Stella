<template>
  <div class="channel">
    <header class="channel__header">
      <div>
        <h1 class="channel__title">微信渠道</h1>
        <p class="channel__subtitle">本机 Windows 微信接入。设置全局一份，切换伴侣不影响；修改后要重启渠道才生效。</p>
      </div>
      <StellaButton variant="assist" size="sm" @click="openLogs">查看运行日志</StellaButton>
    </header>

    <StellaSkeleton v-if="loading" :rows="6" />
    <StellaInlineError v-else-if="loadError" :error="loadError" :retry="load" />

    <StellaGlassCard v-else-if="settings && !settings.account.configured" padding="lg">
      <StellaEmpty title="还没有连接微信" description="连上后，伴侣会回复你勾选的联系人和群，各页实时显示变化。" illustration="contacts" />
      <div class="channel__center">
        <StellaButton variant="primary" @click="router.push('/channels/wechat/setup')">开始连接微信</StellaButton>
      </div>
    </StellaGlassCard>

    <template v-else-if="settings">
      <!-- 状态 -->
      <StellaGlassCard title="连接状态" padding="lg">
        <div class="channel__stack">
          <div class="channel__status-row">
            <StellaStatusLight :status="statusView.light" :label="statusView.label" :detail="reasonText" />
            <StellaBadge :status="settings.mode === 'desktop-full' ? 'success' : 'info'" :text="settings.mode === 'desktop-full' ? '已接入' : '本地模式'" />
          </div>
          <StellaKeyValue :items="statusItems" :columns="2" />

          <!-- K36 账号不符时风险确认被清空，顶部的账号提示已经说清下一步，这里不再重复「换了账号」 -->
          <StellaAlert
            v-if="riskStale && !accountMismatch"
            type="warning"
            :title="riskStale"
            description="确认之前渠道停在「需要确认风险」，不会监听或发送。"
          />
          <StellaAlert
            v-else-if="settings.pending_restart"
            type="info"
            title="有修改还没生效"
            description="重启渠道后按新的白名单、主用户和高级设置运行。"
          />
          <!-- G27：发送暂停（结果不明且自动核对没能恢复）单独醒目提示，给「我已核对，继续发送」 -->
          <SendPausedBanner
            v-if="sendPaused"
            :status="settings.status"
            :reason-code="settings.reason_code"
            :hold-reason="settings.send_hold_reason"
            @resumed="onResumed"
          />
          <StellaAlert
            v-else-if="settings.status === 'degraded'"
            type="warning"
            title="渠道已降级"
            :description="degradedText"
          />
          <StellaInlineError v-if="actionFailure" :error="actionFailure" />
          <p v-if="job.running.value" class="channel__hint" aria-live="polite">{{ job.stage.value }}……</p>

          <div class="channel__actions">
            <StellaButton variant="secondary" :disabled="busy" @click="changeAccount">更换微信账号</StellaButton>
            <StellaPopconfirm
              v-if="settings.enabled"
              title="立即停止监听和发送？配置和历史都会保留。"
              danger
              confirm-text="停止"
              @confirm="stopChannel"
            >
              <StellaButton variant="danger" :loading="stopping" :disabled="busy && !stopping">立即停止监听/发送</StellaButton>
            </StellaPopconfirm>
            <StellaButton v-if="riskStale" variant="primary" :disabled="busy" @click="router.push('/channels/wechat/setup')">
              重新确认风险
            </StellaButton>
            <StellaButton
              v-else-if="!settings.enabled || settings.pending_restart || settings.status === 'degraded' || settings.status === 'failed'"
              :variant="sendPaused ? 'secondary' : 'primary'"
              :loading="job.running.value"
              :disabled="busy && !job.running.value"
              @click="startChannel"
            >
              {{ settings.enabled ? '重启渠道' : '启用渠道' }}
            </StellaButton>
          </div>
        </div>
      </StellaGlassCard>

      <!-- 会话与主用户 -->
      <StellaGlassCard title="回复范围" padding="lg">
        <div class="channel__stack">
          <p class="channel__text">只回复下面这些会话；群里只在被 @ 或叫到名字时回复。</p>
          <ul class="channel__tags" aria-label="白名单">
            <li v-for="item in settings.allowlist" :key="item.conversation_ref">
              <StellaBadge :text="`${item.label}${item.kind === 'group' ? ' · 群' : ''}`" />
            </li>
          </ul>
          <p class="channel__text">
            这就是我：
            <strong v-if="settings.primary_user">{{ settings.primary_user.label }}</strong>
            <span v-else-if="settings.primary_user_skipped">已跳过。照常聊天，但约定不会进入日程，伴侣主页会一直提示。</span>
            <span v-else>还没有指定。</span>
          </p>
          <PrimaryTierSlider
            :model-value="settings.primary_user_min_tier"
            :policies="settings.relationship_tier_policies"
            :disabled="!settings.primary_user"
            :disabled-reason="tierDisabledReason"
            :saving="savingTier"
            :error="tierFailure"
            @change="saveTier"
          />
          <div class="channel__actions">
            <StellaButton variant="secondary" :disabled="busy" @click="openEditor">修改会话和「这就是我」</StellaButton>
          </div>
        </div>
      </StellaGlassCard>

      <!-- 需要处理的回复（D3） -->
      <StellaGlassCard title="需要处理的回复" padding="lg">
        <div class="channel__stack">
          <StellaEmpty v-if="failures.length === 0" size="sm" title="没有发送失败的回复" description="确定没发出去、自动重发一次也没成功的回复会出现在这里，可以原样重发。" />
          <ul v-else class="channel__failures">
            <li v-for="item in failures" :key="item.failureId" class="channel__failure">
              <div>
                <p class="channel__text">
                  {{ item.scopeId === 'wechatauto-group' ? '群聊' : '私聊' }}里的一条回复没有发出去
                  <!-- G28 / K30：恢复发送后已经自动重发过一次，仍没发出去 -->
                  <StellaBadge v-if="item.autoResent" class="channel__failure-tag" status="warning" text="已自动重发过一次" />
                </p>
                <p class="channel__hint">{{ timeOf(item.at) }} · 每条最多重试 3 次，不会重新生成内容</p>
                <StellaInlineError v-if="retryErrors[item.failureId]" :error="retryErrors[item.failureId]" />
              </div>
              <StellaButton
                variant="secondary"
                size="sm"
                :loading="retryingId === item.failureId"
                :disabled="!item.retryable || exhausted.has(item.failureId) || (retryingId !== null && retryingId !== item.failureId)"
                @click="retry(item.failureId)"
              >
                重试这条回复
              </StellaButton>
            </li>
          </ul>
          <p class="channel__hint">结果不明的回复可能已经发出，不会出现在这里。</p>
        </div>
      </StellaGlassCard>

      <!-- 最近动态 -->
      <StellaGlassCard title="最近动态" padding="lg">
        <div class="channel__stack">
          <div class="channel__status-row">
            <p class="channel__hint">打开本页之后的事件，来自事件流。</p>
            <StellaStatusLight :status="liveLight.status" :label="liveLight.label" />
          </div>
          <StellaEmpty v-if="activity.length === 0" size="sm" title="还没有新动态" description="白名单会话里有新消息时会实时出现在这里。" />
          <ul v-else class="channel__activity">
            <li v-for="item in activity" :key="item.id" class="channel__activity-row">
              <span class="channel__activity-time">{{ timeOf(item.occurred_at) }}</span>
              <StellaTooltip v-if="mediaHint(item)" :content="mediaHint(item)">
                <span class="channel__text channel__text--hint" tabindex="0">{{ describe(item) }}</span>
              </StellaTooltip>
              <span v-else class="channel__text">{{ describe(item) }}</span>
            </li>
          </ul>
          <div v-if="liveEvents.state === 'failed' || liveEvents.state === 'degraded'" class="channel__actions">
            <StellaButton variant="secondary" size="sm" @click="liveEvents.reconnect()">重新连接实时更新</StellaButton>
          </div>
        </div>
      </StellaGlassCard>

      <!-- 主动消息与高级 -->
      <StellaGlassCard title="主动消息与高级设置" padding="lg">
        <div class="channel__stack">
          <StellaSwitch
            v-model="proactiveDraft"
            label="允许她主动找你（默认关闭，只对白名单里的联系人）"
            :disabled="busy || privateAllowlist.length === 0"
          />
          <StellaCheckbox
            v-if="proactiveDraft"
            v-model="targetsDraft"
            :options="privateAllowlist.map(item => ({ label: item.label, value: item.conversation_ref }))"
            aria-label="主动消息对象"
            :disabled="busy"
          />
          <!-- D26 §7 / G33：私聊里自然收尾，默认开 -->
          <div class="channel__closure">
            <StellaSwitch v-model="naturalEndDraft" label="对话自然收尾" :disabled="busy" />
            <p class="channel__hint">
              私聊聊到互道晚安、说再见或对方说去忙时，她会先简短收个尾，之后对方只回「嗯」「好的」这类附和，她就不再接着回，
              收尾后一段时间也不会主动找对方。对方提问、请她帮忙、分享照片或链接、在倾诉、或者隔了 6 小时以上再说话，她一定会回。
              关掉后每条都回。群聊不受影响。
            </p>
          </div>
          <StellaCollapse v-model="advancedOpen" :items="[{ name: 'advanced', title: '高级', description: '回合节奏、读取间隔和安静时段，默认值沿用 Core' }]">
            <template #advanced>
              <div class="channel__grid">
                <label v-for="field in ADVANCED_FIELDS" :key="field.key" class="channel__field">
                  <span class="channel__field-label">{{ field.label }}</span>
                  <StellaInputNumber
                    v-model="advancedDraft[field.key]"
                    :min="field.min"
                    :max="field.max"
                    :step="field.step"
                    :precision="field.precision"
                    :aria-label="field.label"
                    :disabled="busy"
                  />
                </label>
              </div>
              <StellaSwitch v-model="memoryExtractionDraft" label="从聊天里提取记忆" :disabled="busy" />
            </template>
          </StellaCollapse>
          <StellaInlineError v-if="saveFailure" :error="saveFailure" />
          <div class="channel__actions">
            <StellaButton variant="ghost" :disabled="!dirty || savingPrefs" @click="resetDrafts">撤销修改</StellaButton>
            <StellaButton variant="secondary" :loading="savingPrefs" :disabled="!dirty || (busy && !savingPrefs)" @click="savePrefs">保存（重启后生效）</StellaButton>
          </div>
        </div>
      </StellaGlassCard>

      <p class="channel__hint">
        风险确认：{{ settings.risk_ack ? `${timeOf(settings.risk_ack.acknowledged_at)}，说明版本 ${settings.risk_ack.version}` : '还没有确认' }}
      </p>
    </template>

    <StellaDrawer v-model:visible="editorOpen" title="修改回复范围" size="520px" :loading="savingScope">
      <div class="channel__stack">
        <WechatConversationPicker
          v-model="editAllow"
          :items="conversations"
          :loading="conversationsLoading"
          :error="conversationsError"
          :disabled="savingScope"
          @reload="loadConversations"
        />
        <p class="channel__field-label">这就是我</p>
        <StellaRadioGroup
          v-if="editPrivate.length"
          v-model="editPrimary"
          :options="[{ label: '先不指定（约定不进日程）', value: SKIP }, ...editPrivate.map(item => ({ label: item.label, value: item.conversation_ref }))]"
          aria-label="这就是我"
          :disabled="savingScope"
        />
        <p v-else class="channel__hint">勾选的会话里没有联系人，「这就是我」会记为跳过。</p>
        <StellaInlineError v-if="scopeFailure" :error="scopeFailure" />
        <div class="channel__actions">
          <StellaButton variant="ghost" :disabled="savingScope" @click="editorOpen = false">取消</StellaButton>
          <StellaButton variant="primary" :loading="savingScope" :disabled="editAllow.length === 0 || conversationsLoading" @click="saveScope">保存</StellaButton>
        </div>
      </div>
    </StellaDrawer>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCheckbox,
  StellaCollapse,
  StellaDrawer,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaInputNumber,
  StellaKeyValue,
  StellaPopconfirm,
  StellaRadioGroup,
  StellaSkeleton,
  StellaStatusLight,
  StellaSwitch,
  StellaTooltip,
  feedback,
  type StellaKeyValueItem,
  type StellaOptionValue
} from '@/components/ui'
import PrimaryTierSlider from '@/components/channels/PrimaryTierSlider.vue'
import SendPausedBanner from '@/components/channels/SendPausedBanner.vue'
import WechatConversationPicker from '@/components/channels/WechatConversationPicker.vue'
import { statusOf } from '@/components/channels/labels'
import { useChannelJob } from '@/components/channels/useChannelJob'
import {
  isAccountIdentityUnavailable,
  isAccountMismatch,
  isSendPaused,
  sendPauseCause,
  wechatChannelService,
  type ChannelAdvanced,
  type ChannelSettings,
  type ChannelSettingsPatch,
  type ChannelStatusView,
  type ConversationCandidate,
  type RelationshipTier,
  type RiskText
} from '@/api/wechatChannel'
import { requestFailure, type RequestFailure } from '@/api/response'
import { ERROR_CODE_COPY } from '@/api/errors'
import { useCompanionStore } from '@/stores/companion'
import { useLiveEventsStore } from '@/stores/liveEvents'
import { openReplyFailures, type ChannelEvent } from '@/utils/channelEvents'
import { formatProjectDateTime } from '@/utils/time'
import { isMediaReadable, mediaPlaceholder, mediaReasonText, mediaSummary, type InboundMedia } from '@/utils/inboundMedia'

/**
 * 渠道设置页（v1.1 G4，N8 §4 + 第三稿 D3 / D4）。
 *
 * - 设置只读脱敏字段；改动先落库、标「待重启」，由「重启渠道」生效，不在保存时偷偷启动
 * - 「立即停止监听/发送」是 enabled=false，配置与历史不删
 * - 换账号走指引（要重新选白名单并确认风险，D4）；说明升级时只要求重新确认
 * - 状态与「需要处理的回复」跟着事件流更新，不轮询
 */
type AdvancedKey = Exclude<keyof ChannelAdvanced, 'memory_extraction_enabled' | 'natural_end_enabled' | 'natural_end_gap_hours' | 'natural_end_busy_cooldown_hours'>
const ADVANCED_FIELDS: Array<{ key: AdvancedKey; label: string; min: number; max: number; step: number; precision?: number }> = [
  { key: 'interval_seconds', label: '读取间隔（秒）', min: 0.5, max: 10, step: 0.5, precision: 1 },
  { key: 'turn_quiet_seconds', label: '安静等待（秒）', min: 0.05, max: 60, step: 0.5, precision: 2 },
  { key: 'turn_active_seconds', label: '连续输入等待（秒）', min: 0.05, max: 60, step: 0.5, precision: 2 },
  { key: 'turn_continuation_seconds', label: '续写等待（秒）', min: 0.05, max: 60, step: 0.5, precision: 2 },
  { key: 'turn_max_seconds', label: '一轮最长（秒）', min: 0.05, max: 120, step: 1, precision: 2 },
  { key: 'proactive_cooldown_seconds', label: '主动消息冷却（秒）', min: 60, max: 86400, step: 60 },
  { key: 'proactive_role_daily_hard_cap', label: '每天主动消息上限', min: 0, max: 50, step: 1 },
  { key: 'quiet_start_minute', label: '安静时段开始（当天第几分钟）', min: 0, max: 1439, step: 30 },
  { key: 'quiet_end_minute', label: '安静时段结束（当天第几分钟）', min: 0, max: 1439, step: 30 }
]
const SKIP = '__skip__'

const router = useRouter()
const companionStore = useCompanionStore()
const liveEvents = useLiveEventsStore()
const job = useChannelJob()

const loading = ref(true)
const loadError = ref<RequestFailure | null>(null)
const settings = ref<ChannelSettings | null>(null)
const risk = ref<RiskText | null>(null)
const actionFailure = ref<RequestFailure | null>(null)
const stopping = ref(false)

const busy = computed(() => job.running.value || stopping.value || savingPrefs.value)
/** G33 / K36：电脑上登录的微信不是选定的账号 */
const accountMismatch = computed(() => isAccountMismatch(settings.value))
/** G34 / K42：读不到登录的账号，停在 awaiting_account 每 10 秒重读 */
const identityUnavailable = computed(() => isAccountIdentityUnavailable(settings.value))
const statusView = computed(() => {
  if (accountMismatch.value) return { light: 'error' as const, label: '登录的微信账号不对' }
  if (identityUnavailable.value) return { light: 'warn' as const, label: '正在等待读到微信账号' }
  return statusOf(settings.value?.status)
})
/** 状态旁的原因：按错误码给中文说明，不直接显示码 */
const reasonText = computed(() => {
  const code = settings.value?.reason_code
  // G28 / K30：输入框里有别人的文字而暂停时，「可能已经发出」不准确
  if (isSendPaused(settings.value) && sendPauseCause(settings.value) === 'foreign_input') return '输入框里有不是要发的文字，已暂停。'
  return code ? ERROR_CODE_COPY[code]?.message ?? code : ''
})
const privateAllowlist = computed(() => (settings.value?.allowlist ?? []).filter(item => item.kind === 'private'))

const statusItems = computed<StellaKeyValueItem[]>(() => {
  const s = settings.value
  if (!s) return []
  return [
    { label: '微信账号', value: s.account.label ? `${s.account.label} ··${s.account.last4}` : null },
    { label: '回复范围', value: `${s.allowlist.filter(item => item.kind === 'private').length} 个联系人、${s.allowlist.filter(item => item.kind === 'group').length} 个群` },
    { label: '主动消息', value: s.proactive_enabled ? '已开启' : '关闭' },
    { label: '桥接版本', value: s.bridge_revision ? s.bridge_revision.slice(0, 12) : null, mono: true, copyable: Boolean(s.bridge_revision) }
  ]
})

/** D4：确认记录对应的账号或说明版本变了，需要重新确认 */
const riskStale = computed(() => {
  const s = settings.value
  if (!s?.account.configured || !risk.value) return ''
  if (!s.risk_ack) return '换了微信账号，需要重新确认风险说明'
  if (s.risk_ack.account_ref !== s.account.account_ref) return '换了微信账号，需要重新确认风险说明'
  if (s.risk_ack.version !== risk.value.text_version) return '风险说明更新了，需要重新确认'
  return ''
})
const sendPaused = computed(() => isSendPaused(settings.value))

/** G27：解除后只改状态，设置不用重读；之后的 channel.status_changed 会再对一次 */
function onResumed(view: ChannelStatusView) {
  if (settings.value) settings.value = { ...settings.value, status: view.status, reason_code: view.reason_code, send_hold_reason: view.send_hold_reason ?? null }
}

const degradedText = computed(() => (settings.value?.reason_code === 'WECHAT_SEND_UNCONFIRMED'
  ? '有一条回复发出后没能确认，可能已经发出。为避免重复已停止后续发送。检查电脑上的微信后重启渠道。'
  : '只能读不能可靠发送，或反之。检查微信窗口和登录状态后重启渠道。'))

async function load() {
  loading.value = true
  loadError.value = null
  try {
    void companionStore.load()
    const [current, text] = await Promise.all([wechatChannelService.getSettings(), wechatChannelService.riskText()])
    settings.value = current
    risk.value = text
    resetDrafts()
  } catch (error) {
    loadError.value = requestFailure(error)
  } finally {
    loading.value = false
  }
}

async function reloadSettings() {
  try {
    settings.value = await wechatChannelService.getSettings()
  } catch (error) {
    actionFailure.value = requestFailure(error)
  }
}

async function startChannel() {
  actionFailure.value = null
  try {
    if (!settings.value?.enabled) settings.value = await wechatChannelService.patchSettings({ enabled: true })
    const final = await job.run(() => wechatChannelService.restart())
    if (!final && job.failure.value) actionFailure.value = job.failure.value
    else if (final?.status === 'failed') actionFailure.value = job.failure.value
  } catch (error) {
    actionFailure.value = requestFailure(error)
  } finally {
    await reloadSettings()
  }
}

async function stopChannel() {
  actionFailure.value = null
  stopping.value = true
  try {
    settings.value = await wechatChannelService.patchSettings({ enabled: false })
  } catch (error) {
    actionFailure.value = requestFailure(error)
  } finally {
    stopping.value = false
  }
}

async function changeAccount() {
  const ok = await feedback.confirm({
    title: '更换微信账号？',
    message: '换账号后要重新选择会话、「这就是我」，并为新账号确认风险说明。历史消息和记忆不会删除。',
    confirmText: '去更换'
  })
  if (ok) void router.push({ path: '/channels/wechat/setup', query: { change: 'account' } })
}

// ------------------------------------------------------------ 回复范围
const editorOpen = ref(false)
const conversations = ref<ConversationCandidate[]>([])
const conversationsLoading = ref(false)
const conversationsError = ref<RequestFailure | null>(null)
const editAllow = ref<string[]>([])
const editPrimary = ref<StellaOptionValue | undefined>(undefined)
const savingScope = ref(false)
const scopeFailure = ref<RequestFailure | null>(null)
const editPrivate = computed(() => conversations.value.filter(item => item.kind === 'private' && editAllow.value.includes(item.conversation_ref)))

async function loadConversations() {
  const account = settings.value?.account.account_ref
  if (!account) return
  conversationsLoading.value = true
  conversationsError.value = null
  try {
    conversations.value = await wechatChannelService.conversations(account)
  } catch (error) {
    conversationsError.value = requestFailure(error)
  } finally {
    conversationsLoading.value = false
  }
}

function openEditor() {
  const s = settings.value
  if (!s) return
  editAllow.value = s.allowlist.map(item => item.conversation_ref)
  editPrimary.value = s.primary_user?.conversation_ref ?? (s.primary_user_skipped ? SKIP : undefined)
  scopeFailure.value = null
  editorOpen.value = true
  void loadConversations()
}

async function saveScope() {
  savingScope.value = true
  scopeFailure.value = null
  try {
    const chosen = new Set(editAllow.value)
    const allowlist = conversations.value
      .filter(item => chosen.has(item.conversation_ref))
      .map(({ conversation_ref, kind, label }) => ({ conversation_ref, kind, label }))
    await wechatChannelService.patchSettings({ allowlist })
    const primary = editPrimary.value && editPrimary.value !== SKIP && chosen.has(String(editPrimary.value)) ? [String(editPrimary.value)] : []
    settings.value = await wechatChannelService.patchSettings({ primary_users: primary })
    editorOpen.value = false
  } catch (error) {
    scopeFailure.value = requestFailure(error)
    void reloadSettings()
  } finally {
    savingScope.value = false
  }
}

// ------------------------------------------------------------ 最低关系（G20，D16：立即生效，不标待重启）
const savingTier = ref(false)
const tierFailure = ref<RequestFailure | null>(null)
const tierDisabledReason = computed(() =>
  settings.value?.primary_user_skipped
    ? '已跳过「这就是我」。最低关系只对你指定的那个联系人生效，先点下面的按钮选一个。'
    : '还没有指定「这就是我」。最低关系只对你指定的那个联系人生效。'
)

async function saveTier(tier: RelationshipTier) {
  savingTier.value = true
  tierFailure.value = null
  try {
    settings.value = await wechatChannelService.patchSettings({ primary_user_min_tier: tier })
    feedback.success('已保存最低关系，立即生效')
  } catch (error) {
    tierFailure.value = requestFailure(error)
    void reloadSettings()
  } finally {
    savingTier.value = false
  }
}

// ------------------------------------------------------------ 主动消息与高级
const proactiveDraft = ref(false)
const targetsDraft = ref<StellaOptionValue[]>([])
const advancedOpen = ref<string[]>([])
const advancedDraft = reactive<Record<AdvancedKey, number | null>>({} as Record<AdvancedKey, number | null>)
const memoryExtractionDraft = ref(true)
/** D26 §7：默认开；后端没给时按默认值显示 */
const naturalEndDraft = ref(true)
const savingPrefs = ref(false)
const saveFailure = ref<RequestFailure | null>(null)

function resetDrafts() {
  const s = settings.value
  if (!s) return
  proactiveDraft.value = Boolean(s.proactive_enabled)
  targetsDraft.value = [...(s.proactive_targets ?? [])]
  for (const field of ADVANCED_FIELDS) advancedDraft[field.key] = s.advanced?.[field.key] ?? null
  memoryExtractionDraft.value = s.advanced?.memory_extraction_enabled ?? true
  naturalEndDraft.value = s.advanced?.natural_end_enabled ?? true
  saveFailure.value = null
}

const prefsPatch = computed<ChannelSettingsPatch>(() => {
  const s = settings.value
  if (!s) return {}
  const patch: ChannelSettingsPatch = {}
  if (proactiveDraft.value !== Boolean(s.proactive_enabled)) patch.proactive_enabled = proactiveDraft.value
  const targets = targetsDraft.value.map(String)
  if (JSON.stringify([...targets].sort()) !== JSON.stringify([...(s.proactive_targets ?? [])].sort())) patch.proactive_targets = targets
  const advanced: Partial<ChannelAdvanced> = {}
  for (const field of ADVANCED_FIELDS) {
    const value = advancedDraft[field.key]
    if (value !== null && value !== s.advanced?.[field.key]) advanced[field.key] = value
  }
  if (memoryExtractionDraft.value !== (s.advanced?.memory_extraction_enabled ?? true)) advanced.memory_extraction_enabled = memoryExtractionDraft.value
  if (naturalEndDraft.value !== (s.advanced?.natural_end_enabled ?? true)) advanced.natural_end_enabled = naturalEndDraft.value
  if (Object.keys(advanced).length) patch.advanced = advanced
  return patch
})
const dirty = computed(() => Object.keys(prefsPatch.value).length > 0)

async function savePrefs() {
  savingPrefs.value = true
  saveFailure.value = null
  try {
    settings.value = await wechatChannelService.patchSettings(prefsPatch.value)
    resetDrafts()
  } catch (error) {
    saveFailure.value = requestFailure(error)
  } finally {
    savingPrefs.value = false
  }
}

// ------------------------------------------------------------ 事件流
const failures = computed(() => openReplyFailures(liveEvents.recent))
const retryingId = ref<string | null>(null)
const retryErrors = reactive<Record<string, RequestFailure>>({})
const exhausted = reactive(new Set<string>())

async function retry(failureId: string) {
  retryingId.value = failureId
  delete retryErrors[failureId]
  try {
    await wechatChannelService.retryReply(failureId)
  } catch (error) {
    const failure = requestFailure(error)
    retryErrors[failureId] = failure
    if (failure.code === 'REPLY_RETRY_LIMIT_REACHED' || failure.code === 'REPLY_RETRY_NOT_FOUND'
      || (failure.code === 'WECHAT_SEND_FAILED' && failure.details?.retryable === false)) exhausted.add(failureId)
  } finally {
    retryingId.value = null
  }
}

const activity = computed(() => liveEvents.recent
  .filter(item => ['wechat.inbound_message', 'wechat.reply_sent', 'channel.status_changed', 'memory.written', 'run.log'].includes(item.event))
  .slice(-12)
  .reverse())

function describe(event: ChannelEvent) {
  const data = event.data as Record<string, unknown>
  switch (event.event) {
    case 'wechat.inbound_message': {
      // G26：只写表情、图片的占位（没读到的标「未能读取」），不写消息正文
      const media = mediaSummary(Array.isArray(data.media) ? (data.media as InboundMedia[]) : [])
      return `收到 ${String(data.sender_label || '白名单会话')} 的消息${media ? ` ${media}` : ''}`
    }
    case 'wechat.reply_sent': return data.retried ? '重试后回复已发出并确认' : '回复已发出并确认'
    case 'channel.status_changed': return `渠道状态：${statusOf(String(data.status)).label}`
    case 'memory.written': return '写入了一条新记忆'
    case 'run.log': return String(data.message || data.code)
    default: return event.event
  }
}

/** G26：没读到的表情、图片，悬停看原因 */
function mediaHint(event: ChannelEvent): string {
  if (event.event !== 'wechat.inbound_message') return ''
  const media = (event.data as { media?: InboundMedia[] }).media
  if (!Array.isArray(media)) return ''
  return media.filter(item => !isMediaReadable(item)).map(item => `${mediaPlaceholder(item)}：${mediaReasonText(item.reason)}`).join('；')
}

const liveLight = computed(() => {
  switch (liveEvents.state) {
    case 'open': return { status: 'ok' as const, label: '实时连接中' }
    case 'connecting':
    case 'reconnecting': return { status: 'unknown' as const, label: '正在连接' }
    case 'degraded':
    case 'failed': return { status: 'error' as const, label: '实时更新已断开' }
    default: return { status: 'offline' as const, label: '未连接' }
  }
})

function timeOf(value: string) {
  return formatProjectDateTime(new Date(value), { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

function openLogs() {
  void router.push({ path: '/diagnostics', query: { tab: 'logs' } })
}

let unsubscribe: (() => void) | null = null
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
          settings.value = { ...settings.value, status: event.data.status as ChannelSettings['status'], reason_code: (event.data.reason_code as string | null) ?? null, send_hold_reason: (event.data.send_hold_reason as string | null) ?? null }
          // K42 / K54 自动恢复时从本地模式回到 desktop-full：事件只带状态，模式等字段要重读设置
          const mode = (event.data.capabilities as { mode?: string } | undefined)?.mode
          if (mode && mode !== settings.value.mode) void reloadSettings()
        }
      },
      onResync: () => void reloadSettings()
    })
  },
  { immediate: true }
)

onMounted(load)
onBeforeUnmount(() => unsubscribe?.())
</script>

<style scoped>
.channel {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 880px;
}

.channel__header,
.channel__status-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-lg);
}

.channel__status-row {
  align-items: center;
}

.channel__title {
  margin: 0;
  font-size: var(--font-size-h2);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.channel__subtitle,
.channel__failure-tag {
  margin-left: var(--spacing-xs);
}

.channel__text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.channel__subtitle {
  margin-top: var(--spacing-xs);
}

.channel__closure {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.channel__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.channel__stack {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.channel__center {
  display: flex;
  justify-content: center;
}

.channel__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

.channel__tags {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
}

.channel__failures,
.channel__activity {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.channel__failure {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
  border: 1px solid color-mix(in srgb, var(--color-error) 35%, transparent);
  border-radius: var(--radius-md);
}

.channel__activity-row {
  display: flex;
  gap: var(--spacing-md);
}

.channel__activity-time {
  flex: none;
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.channel__grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: var(--spacing-md);
  margin-bottom: var(--spacing-md);
}

.channel__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.channel__field-label {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

/* G26：有没读到的表情、图片，可以悬停看原因 */
.channel__text--hint {
  text-decoration: underline dotted;
  text-underline-offset: 3px;
  cursor: help;
}
</style>
