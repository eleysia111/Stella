<template>
  <StellaAlert v-if="state === 'mismatch'" type="error" :title="`电脑上登录的微信不是${roleName}的账号`" role="alert">
    <template #default>
      <p class="account-banner__text">
        电脑上登录的微信不是选定的账号，渠道已停下、不会发消息。换回选定账号后会自动继续（每 10 秒检测一次）。
      </p>
      <p class="account-banner__text">
        以后就用现在这个号的话，点「改选账号」重新绑定。改选账号会作废之前的风险确认，要重新确认一次；换回原来的号不用。
      </p>
      <p v-if="recheckText" class="account-banner__text account-banner__result" aria-live="polite">{{ recheckText }}</p>
    </template>
    <template #actions>
      <StellaButton size="sm" variant="secondary" :loading="rechecking" @click="recheck">重新检测</StellaButton>
      <RouteButton to="/channels/wechat/setup?change=account" size="sm" variant="ghost">改选账号</RouteButton>
      <RouteButton v-if="route.path !== '/channels/wechat'" to="/channels/wechat" size="sm" variant="secondary">
        打开微信渠道
      </RouteButton>
    </template>
  </StellaAlert>

  <StellaAlert v-else-if="state === 'unavailable'" type="warning" title="读不到电脑上登录的微信账号" role="alert">
    <template #default>
      <p class="account-banner__text">
        认不出是哪个微信号，为了不从别人的号发出消息，微信渠道已经停下：不读新消息，一条也不会发。
      </p>
      <p class="account-banner__text">请确认电脑上的微信已经打开，并且登录了{{ roleName }}的账号。</p>
      <p class="account-banner__text" aria-live="polite">正在等待读到账号（每 10 秒检测一次），读到后自动继续，不用手动重启。</p>
      <p v-if="recheckText" class="account-banner__text account-banner__result" aria-live="polite">{{ recheckText }}</p>
      <StellaCollapse v-if="stepText" v-model="detailOpen" class="account-banner__detail" :items="DETAIL_ITEMS">
        <template #detail>
          <p class="account-banner__text">卡在这一步：{{ stepText }}</p>
        </template>
      </StellaCollapse>
    </template>
    <template #actions>
      <StellaButton size="sm" variant="secondary" :loading="rechecking" @click="recheck">重新检测</StellaButton>
      <RouteButton v-if="route.path !== '/channels/wechat'" to="/channels/wechat" size="sm" variant="ghost">打开微信渠道</RouteButton>
    </template>
  </StellaAlert>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { StellaAlert, StellaButton, StellaCollapse, feedback } from '@/components/ui'
import { requestFailure } from '@/api/response'
import RouteButton from '@/components/console/RouteButton.vue'
import { isAccountIdentityUnavailable, isAccountMismatch, wechatChannelService, type ChannelStatusView } from '@/api/wechatChannel'
import { useLiveRefresh } from '@/composables/useLiveRefresh'
import { useRolesStore } from '@/stores/roles'
import { identityStepText } from '@/utils/logDetailText'
import { formatProjectDateTime } from '@/utils/time'

/**
 * 微信账号核对的全站提示，挂在页面顶部，任何页面（含渠道页）都能看到：
 * - G33（K36，N8 文末）：电脑上登录的微信不是选定的账号（awaiting_account + WECHAT_ACCOUNT_MISMATCH）
 * - G34（K42，N8 文末 K42 节）：读不到登录的账号（awaiting_account + WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE）。
 *   后端每 10 秒重读、读到选定账号就自动启动。有 identity_step 时在「详情」里写成中文
 * - G38（K54，N8 文末 K54 节）：两种都由后端每 10 秒自动重读；「重新检测」立刻读一次，结果写在横幅里。
 *   换回选定账号后渠道自动恢复、风险确认保留；只有「改选账号」（重走绑定）会作废风险确认
 * 状态跟着事件流的 channel.status_changed 和重连后的重读走，不轮询。
 */
const DETAIL_ITEMS = [{ name: 'detail', title: '详情' }]

const route = useRoute()
const roles = useRolesStore()
const view = ref<ChannelStatusView | null>(null)
const detailOpen = ref<string[]>([])

/** 渠道属于运行中的伴侣；注册表没读到时不猜名字 */
const roleName = computed(() => {
  const id = roles.activeRoleId
  return id ? ` ${roles.display(id).name} ` : '伴侣'
})

const state = computed<'mismatch' | 'unavailable' | null>(() => {
  if (isAccountMismatch(view.value)) return 'mismatch'
  return isAccountIdentityUnavailable(view.value) ? 'unavailable' : null
})
const stepText = computed(() => identityStepText(view.value?.identity_step))

const rechecking = ref(false)
const recheckText = ref('')

/** K54：立刻重读一次登录账号；正在检测时后端不排队、直接返回当前状态 */
async function recheck() {
  rechecking.value = true
  try {
    const next = await wechatChannelService.recheckAccount()
    const before = state.value
    view.value = next
    const at = formatProjectDateTime(new Date(), { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
    if (isAccountMismatch(next)) recheckText.value = `${at} 检测过：电脑上登录的仍然不是选定的账号。`
    else if (isAccountIdentityUnavailable(next)) {
      recheckText.value = `${at} 检测过：${before === 'mismatch' ? '这次没读到登录的账号' : '还是读不到登录的账号'}，会继续每 10 秒检测。`
    } else {
      recheckText.value = ''
      feedback.success('已经是选定的微信账号，渠道继续运行')
    }
  } catch (error) {
    recheckText.value = `检测没有完成：${requestFailure(error).message}`
  } finally {
    rechecking.value = false
  }
}

async function check() {
  try {
    view.value = await wechatChannelService.status()
  } catch (error) {
    // 读不到渠道状态（本地服务还没好、没有渠道）时保持原判断，下次事件再读；只记类型
    console.warn('channel status read failed:', error instanceof Error ? error.name : typeof error)
  }
}

useLiveRefresh({ channel: check }, { debounceMs: 300 })
onMounted(() => void check())
</script>

<style scoped>
.account-banner__text {
  margin: 0;
  line-height: var(--line-height-normal);
}

.account-banner__text + .account-banner__text {
  margin-top: var(--spacing-xs);
}

.account-banner__result {
  font-weight: var(--font-weight-medium);
}

.account-banner__detail {
  margin-top: var(--spacing-sm);
}
</style>
