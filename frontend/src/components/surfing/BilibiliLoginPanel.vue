<template>
  <div class="bili-login">
    <!-- D27 §6.6：扫码前必须先看到这段话，原文照抄 -->
    <StellaAlert type="warning" title="扫码前请先看这段" :description="BILIBILI_RISK_TEXT" />

    <div class="bili-login__row">
      <div class="bili-login__state">
        <StellaBadge :status="badge.status" :text="badge.text" />
        <span class="bili-login__detail">{{ loginStateText(source.login_state, source.logged_in_at) }}</span>
      </div>
      <div class="bili-login__actions">
        <StellaButton
          v-if="source.login_state === 'logged_in'"
          size="sm"
          variant="danger"
          :loading="loggingOut"
          @click="logout"
        >退出登录并删除凭证</StellaButton>
        <StellaButton v-else size="sm" :loading="starting" @click="open">
          {{ source.login_state === 'expired' ? '重新扫码登录' : '扫码登录' }}
        </StellaButton>
      </div>
    </div>

    <StellaAlert v-if="source.login_state === 'expired'" type="info" title="B 站登录已失效" description="凭证已经删掉，现在按匿名看热门。想看登录后的推荐和字幕，重新扫码就行。" />
    <StellaAlert v-if="pause" type="warning" title="B 站来源暂停中" :description="pause" />
    <StellaAlert v-if="unavailable" type="warning" title="现在没法扫码登录" :description="unavailable" />
    <StellaInlineError v-if="failure" :error="failure" />
    <p v-if="loggedOut || source.login_state === 'logged_in'" class="bili-login__hint">
      退出登录只删除这台电脑上的凭证，不会通知 B 站。{{ BILIBILI_LOGOUT_TEXT }}。
    </p>

    <StellaModal :visible="modalOpen" title="扫码登录 B 站" width="420px" @update:visible="value => !value && close()">
      <div class="bili-login__modal">
        <p class="bili-login__hint">{{ BILIBILI_RISK_TEXT }}</p>
        <div class="bili-login__qr" :class="{ 'is-expired': pollState === 'expired' }">
          <img v-if="login" :src="login.qr_image" alt="B 站登录二维码" class="bili-login__qr-image" />
          <StellaSpinner v-else-if="starting" show-label label="正在向 B 站要二维码" />
        </div>
        <p class="bili-login__poll" role="status" aria-live="polite">
          <StellaSpinner v-if="pollState === 'scanned'" size="sm" />
          {{ POLL_STATE_TEXT[pollState] }}
        </p>
        <p v-if="pollState === 'scanned'" class="bili-login__hint">手机上确认以后，这里最多晚 10 秒显示登录成功。</p>
        <StellaAlert v-if="pollFailure" type="warning" :title="pollFailure.message" description="会继续每 2 秒查一次。" />
      </div>
      <template #footer>
        <StellaButton v-if="pollState === 'expired'" variant="secondary" :loading="starting" @click="restart">重新生成二维码</StellaButton>
        <StellaButton variant="ghost" @click="close">关闭</StellaButton>
      </template>
    </StellaModal>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { StellaAlert, StellaBadge, StellaButton, StellaInlineError, StellaModal, StellaSpinner, feedback } from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { surfingService, type BilibiliLoginPollState, type BilibiliLoginStart, type BilibiliSource } from '@/api/surfing'
import {
  BILIBILI_LOGOUT_TEXT,
  BILIBILI_RISK_TEXT,
  loginStateText,
  loginUnavailableText,
  pauseText,
  POLL_STATE_TEXT
} from '@/utils/surfingPresentation'

/**
 * B 站登录区（D27 §6.3、§6.6）。账号是整台机器一个，和当前查看的角色无关。
 * - 风险提示固定显示在登录区最上面，扫码弹窗里再写一遍
 * - 二维码每 2 秒查一次后端（后端最多每 10 秒问一次 B 站）；关掉弹窗只停止查询，二维码没过期时重新打开接着查同一个，
 *   不重新生成（重新生成会撞上 409 BILIBILI_LOGIN_IN_PROGRESS）
 * - 退出登录只删本机凭证，不调用 B 站接口，所以提示去 B 站 App 的登录设备管理里移除这台电脑
 */
const props = defineProps<{ source: BilibiliSource }>()
const emit = defineEmits<{ changed: [] }>()

const POLL_MS = 2000

const modalOpen = ref(false)
const starting = ref(false)
const loggingOut = ref(false)
const loggedOut = ref(false)
const login = ref<BilibiliLoginStart | null>(null)
const pollState = ref<BilibiliLoginPollState>('waiting')
const pollFailure = ref<RequestFailure | null>(null)
const failure = ref<RequestFailure | null>(null)
const unavailable = ref('')
let timer: ReturnType<typeof setTimeout> | null = null
let controller: AbortController | null = null

const badge = computed((): { status: 'success' | 'warning' | 'info'; text: string } => {
  if (props.source.login_state === 'logged_in') return { status: 'success', text: '已登录' }
  if (props.source.login_state === 'expired') return { status: 'warning', text: '登录失效' }
  return { status: 'info', text: '匿名' }
})
const pause = computed(() => pauseText(props.source.paused_until, props.source.pause_reason))

const loginAlive = () => Boolean(login.value) && pollState.value !== 'expired' && pollState.value !== 'logged_in'
  && Date.parse(login.value!.expires_at) > Date.now()

async function open() {
  failure.value = null
  unavailable.value = ''
  if (loginAlive()) {
    modalOpen.value = true
    schedule(0)
    return
  }
  await start()
}

async function start() {
  starting.value = true
  failure.value = null
  unavailable.value = ''
  try {
    const started = await surfingService.startLogin()
    login.value = started
    pollState.value = 'waiting'
    pollFailure.value = null
    modalOpen.value = true
    schedule(POLL_MS)
  } catch (error) {
    const caught = requestFailure(error)
    if (caught.code === 'BILIBILI_UNAVAILABLE') {
      unavailable.value = loginUnavailableText(caught.details?.reason_code, caught.details?.retry_at)
      modalOpen.value = false
    } else if (modalOpen.value) pollFailure.value = caught
    else failure.value = caught
  } finally {
    starting.value = false
  }
}

function restart() {
  stopPolling()
  login.value = null
  void start()
}

function schedule(delay: number) {
  if (timer) clearTimeout(timer)
  timer = setTimeout(poll, delay)
}

async function poll() {
  const current = login.value
  if (!current || !modalOpen.value) return
  controller = new AbortController()
  try {
    const state = await surfingService.pollLogin(current.login_id, controller.signal)
    pollState.value = state
    pollFailure.value = null
    if (state === 'logged_in') {
      // 成功就关弹窗：页面上的状态徽标和提示已经说明了结果，弹窗里没有可做的事
      close()
      loggedOut.value = false
      feedback.success('B 站登录成功')
      emit('changed')
      return
    }
    if (state === 'expired') return
    schedule(POLL_MS)
  } catch (error) {
    if (isCanceled(error)) return
    const caught = requestFailure(error)
    // 二维码在后端已经丢弃：按过期处理，让用户重新生成
    if (caught.code === 'BILIBILI_LOGIN_NOT_FOUND') {
      pollState.value = 'expired'
      return
    }
    pollFailure.value = caught
    schedule(POLL_MS * 2)
  }
}

function stopPolling() {
  if (timer) clearTimeout(timer)
  timer = null
  controller?.abort()
  controller = null
}

function close() {
  stopPolling()
  modalOpen.value = false
  if (pollState.value === 'logged_in' || pollState.value === 'expired') {
    login.value = null
    pollState.value = 'waiting'
  }
}

async function logout() {
  const ok = await feedback.confirm({
    title: '退出 B 站登录？',
    message: `会删除这台电脑上的 B 站凭证，之后按匿名看热门，所有伴侣都一样。这次登录在 B 站那边要等它自己过期；${BILIBILI_LOGOUT_TEXT}。`,
    confirmText: '退出并删除凭证',
    danger: true
  })
  if (!ok) return
  loggingOut.value = true
  failure.value = null
  try {
    await surfingService.logout()
    loggedOut.value = true
    feedback.success('已退出，本机凭证已删除')
    emit('changed')
  } catch (error) {
    failure.value = requestFailure(error)
  } finally {
    loggingOut.value = false
  }
}

onBeforeUnmount(stopPolling)
</script>

<style scoped>
.bili-login,
.bili-login__modal {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.bili-login__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.bili-login__state {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.bili-login__detail {
  color: var(--color-text-secondary);
}

.bili-login__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.bili-login__qr {
  display: flex;
  align-items: center;
  justify-content: center;
  align-self: center;
  width: 216px;
  height: 216px;
  padding: var(--spacing-sm);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-primary);
}

.bili-login__qr.is-expired .bili-login__qr-image {
  opacity: 0.3;
}

.bili-login__qr-image {
  width: 100%;
  height: 100%;
  image-rendering: pixelated;
}

.bili-login__poll {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-sm);
  margin: 0;
  color: var(--color-text-primary);
  font-weight: var(--font-weight-medium);
}
</style>
