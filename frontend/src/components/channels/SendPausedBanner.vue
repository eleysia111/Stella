<template>
  <StellaAlert v-if="paused" type="error" class="send-paused" :title="title" role="alert">
    <template #default>
      <!-- G28 / K30：输入框里是别人的文字（可能是你自己在打的），Stella 没动它 -->
      <template v-if="cause === 'foreign_input'">
        <p class="send-paused__text">
          输入框里有不是{{ who }}要发的文字，已暂停，请检查微信输入框。那可能是你自己正在打的字，Stella 没有动它。
        </p>
        <p class="send-paused__text">
          把它发出去或者删掉以后，点「我已核对，继续发送」。暂停期间收到的消息照常记下，{{ who }}没发出去的那段恢复后会自动再发一次。
        </p>
      </template>
      <template v-else>
        <p class="send-paused__text">
          为了不重复发送，{{ who }}之后的消息都先停着，收到的消息照常记下。请到电脑上的微信看一眼：
          那条有没有发出去、聊天输入框里有没有残留的文字。处理好后点「我已核对，继续发送」。
        </p>
        <p class="send-paused__text">没发出去的那段恢复后会自动再发一次；再发也失败的，会出现在微信渠道页的「需要处理的回复」里。已经发出去的不用管。</p>
      </template>
      <StellaInlineError v-if="failure" :error="failure" />
    </template>
    <template #actions>
      <StellaButton variant="primary" size="sm" :loading="resuming" @click="resume">我已核对，继续发送</StellaButton>
      <StellaButton v-if="showChannelLink" variant="text" size="sm" @click="router.push('/channels/wechat')">去微信渠道</StellaButton>
    </template>
  </StellaAlert>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { feedback, StellaAlert, StellaButton, StellaInlineError } from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { isSendPaused, sendPauseCause, wechatChannelService, type ChannelStatusView } from '@/api/wechatChannel'
import { useLiveRefresh } from '@/composables/useLiveRefresh'

/**
 * 发送暂停提示（G27，v1.1.6 §7 Q15 = B）。结果不明后自动核对没能恢复（输入框残留清不掉）时，渠道保持
 * degraded / WECHAT_SEND_UNCONFIRMED；这里醒目提示并给「我已核对，继续发送」。
 *
 * - 渠道页把已读到的状态传进来（status / reasonCode），不再单独请求；伴侣主页不传，自己读 /status
 * - 两种用法都跟着事件流的 channel.status_changed 刷新，不轮询
 */
const props = defineProps<{
  status?: string | null
  reasonCode?: string | null
  /** G28：K30 的 send_hold_reason（foreign_input 等）；渠道页传入，伴侣主页从 /status 读 */
  holdReason?: string | null
  /** 伴侣主页显示「去微信渠道」；渠道页本身不需要 */
  showChannelLink?: boolean
  companionName?: string
}>()
const emit = defineEmits<{ resumed: [view: ChannelStatusView] }>()

const router = useRouter()
const own = ref<ChannelStatusView | null>(null)
const resuming = ref(false)
const failure = ref<RequestFailure | null>(null)

const controlled = computed(() => props.status !== undefined)
const paused = computed(() => isSendPaused(controlled.value ? { status: props.status, reason_code: props.reasonCode } : own.value))
const who = computed(() => props.companionName || '伴侣')
const cause = computed(() => sendPauseCause(controlled.value ? { send_hold_reason: props.holdReason } : own.value))
const title = computed(() => (cause.value === 'foreign_input'
  ? '微信发送暂停：输入框里有别的文字'
  : '微信发送暂停：上一条没能确认是否发出'))

async function load() {
  if (controlled.value) return
  try {
    own.value = await wechatChannelService.status()
  } catch {
    // 读不到渠道状态时不显示这条提示；渠道页本身会报错
    own.value = null
  }
}

async function resume() {
  resuming.value = true
  failure.value = null
  try {
    const view = await wechatChannelService.resumeSending()
    own.value = view
    emit('resumed', view)
    // K29：resumed=false 表示后端那边本来就没在暂停（比如已被自动核对恢复），提示消失即可
    if (isSendPaused(view)) failure.value = { status: null, code: 'WECHAT_SEND_UNCONFIRMED', message: '还是没能恢复发送。', hint: '稍后再点一次；仍不行就重启渠道。' }
    else feedback.success(view.resumed ? '已继续发送' : '发送已经恢复了，不用再操作')
  } catch (error) {
    const value = requestFailure(error)
    // K29：自动核对的子进程还在跑时 503 且 retryable=true，等几秒再点就好，不用重启
    failure.value = value.code === 'CHANNEL_CAPABILITY_DEGRADED' && value.details?.retryable === true
      ? { ...value, message: '正在自动核对上一条消息，还不能继续。', hint: '最多一分钟，稍等后再点一次。' }
      : value
  } finally {
    resuming.value = false
  }
}

useLiveRefresh({ channel: load }, { debounceMs: 300 })
watch(paused, value => { if (!value) failure.value = null })
onMounted(load)
</script>

<style scoped>
.send-paused__text {
  margin: 0;
  line-height: var(--line-height-normal);
}

.send-paused__text + .send-paused__text {
  margin-top: var(--spacing-xs);
}
</style>
