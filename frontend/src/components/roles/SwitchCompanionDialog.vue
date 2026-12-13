<template>
  <StellaModal
    :visible="rolesStore.switchDialogOpen"
    :title="title"
    width="480px"
    @update:visible="value => !value && rolesStore.closeSwitch()"
    @closed="rolesStore.resetActivation()"
  >
    <div class="switch-dialog" aria-live="polite">
      <!-- 确认 -->
      <template v-if="phase === 'idle'">
        <!-- 目标就是运行中的角色：不是切换，而是重新读取它的文件让未生效的修改生效（N2 契约 §7 activate） -->
        <ul v-if="reapply" class="switch-dialog__facts">
          <li>会重新读取{{ target?.name }}的人设、说话方式和世界设定，让未生效的修改生效。</li>
          <li>记忆、联系人和关系不受影响。</li>
          <li>重新加载时服务会暂停一会儿，期间伴侣不回复；这段时间收到的消息会在完成后处理。</li>
        </ul>
        <ul v-else class="switch-dialog__facts">
          <li v-if="previous">{{ previous.name }}的记忆、联系人和关系会保留，切回来时恢复。</li>
          <li v-if="target && targetBound">{{ target.name }}会用回她自己原来的记忆。</li>
          <li v-else-if="target">{{ target.name }}会使用她自己的记忆；第一次启用时是空的。</li>
          <li v-if="previous">
            切换期间收到的消息会先暂存：切换成功由{{ target?.name }}处理；切换失败会回到{{ previous.name }}，由{{ previous.name }}处理。
          </li>
          <li>切换时服务会暂停一会儿，期间伴侣不回复。</li>
        </ul>
        <StellaAlert v-if="blockedChannels.length" type="error" title="当前有消息渠道不能安全切换">
          <ul class="switch-dialog__channels">
            <li v-for="channel in blockedChannels" :key="channel.channel_id">{{ channel.channel_id }}：{{ channel.message }}</li>
          </ul>
        </StellaAlert>
      </template>

      <!-- 进行中：阶段文案由后端给出，前端不拼 -->
      <template v-else-if="phase === 'running'">
        <StellaSpinner size="lg" show-label :label="rolesStore.activationJob?.stage_label || '正在提交切换请求'" />
        <p v-if="rolesStore.activationEstimate" class="switch-dialog__hint">大约需要 {{ rolesStore.activationEstimate }} 秒。</p>
      </template>

      <template v-else-if="phase === 'timeout'">
        <StellaAlert type="warning" title="切换仍在后台进行" description="等了很久还没有结束。稍后刷新页面，会自动接着显示进度。" />
      </template>

      <template v-else-if="phase === 'failed'">
        <StellaInlineError :error="failure" />
        <RoleIssueList v-if="issues.length" :issues="issues" />
        <ul v-if="failureChannels.length" class="switch-dialog__channels">
          <li v-for="channel in failureChannels" :key="channel.channel_id">{{ channel.channel_id }}：{{ channel.message }}</li>
        </ul>
        <p v-if="outcome" class="switch-dialog__hint">{{ outcome }}</p>
      </template>
    </div>

    <template #footer>
      <template v-if="phase === 'idle'">
        <StellaButton @click="rolesStore.closeSwitch()">取消</StellaButton>
        <StellaButton variant="primary" :disabled="!target || blockedChannels.length > 0" @click="start">
          {{ reapply ? '重新加载' : previous ? '切换' : '启用' }}
        </StellaButton>
      </template>
      <template v-else>
        <StellaButton v-if="rollbackFailed" variant="assist" @click="goDiagnostics">查看诊断</StellaButton>
        <StellaButton :disabled="phase === 'running'" @click="rolesStore.closeSwitch()">关闭</StellaButton>
      </template>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { StellaAlert, StellaButton, StellaInlineError, StellaModal, StellaSpinner, feedback } from '@/components/ui'
import { ERROR_CODE_COPY, FALLBACK_COPY } from '@/api/errors'
import type { RequestFailure } from '@/api/response'
import type { RoleValidationIssue } from '@/api/roles'
import type { BlockedChannel } from '@/api/system'
import { useCompanionStore } from '@/stores/companion'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'
import RoleIssueList from './RoleIssueList.vue'

/**
 * 切换伴侣（规划 §5.2，N2 契约 §4–§7）。全站一个实例，挂在顶栏；
 * 角色库卡片、顶栏面板通过 rolesStore.requestSwitch(roleId) 打开。
 * 确认文案按契约的数据与消息语义写，失败时说明是否已回滚（审查记录 §4 第 3、4 条）。
 */
const router = useRouter()
const rolesStore = useRolesStore()
const companionStore = useCompanionStore()
const systemStore = useSystemStore()

const phase = computed(() => rolesStore.activationPhase)
const target = computed(() => (rolesStore.switchDialogRoleId ? rolesStore.byId.get(rolesStore.switchDialogRoleId) ?? null : null))
const previous = computed(() => {
  const id = rolesStore.activationPrevious ?? rolesStore.activeRoleId
  return id && id !== target.value?.role_id ? rolesStore.byId.get(id) ?? null : null
})

/** 有上下文绑定 = 以前启用过、有自己的数据；没有绑定的第一次启用是空的（契约 §4） */
const targetBound = computed(() => companionStore.contexts.some(item => item.role_id === target.value?.role_id))

const title = computed(() => {
  if (phase.value === 'failed') return reapply.value ? '重新加载没有完成' : '切换没有完成'
  if (!target.value) return '切换伴侣'
  if (reapply.value) return `重新加载「${target.value.name}」`
  return previous.value ? `将伴侣从「${previous.value.name}」切换为「${target.value.name}」` : `启用「${target.value.name}」`
})

const blockedChannels = computed<BlockedChannel[]>(() => {
  const capability = systemStore.state?.role_switch_capability
  return capability && !capability.supported ? capability.blocked_channels : []
})

/** 目标是正在运行的角色：重新加载，而不是切换 */
const reapply = ref(false)

const job = computed(() => rolesStore.activationJob)
const rollbackFailed = computed(() => job.value?.error?.code === 'ROLE_SWITCH_ROLLBACK_FAILED')

const failure = computed<RequestFailure>(() => {
  if (rolesStore.activationError) return rolesStore.activationError
  const error = job.value?.error
  const code = error?.code ?? 'ROLE_SWITCH_FAILED'
  return { status: null, code, message: ERROR_CODE_COPY[code]?.message ?? error?.message ?? FALLBACK_COPY }
})

const issues = computed(() => (rolesStore.activationError?.details?.issues as RoleValidationIssue[] | undefined) ?? [])
const failureChannels = computed(
  () => (rolesStore.activationError?.details?.blocked_channels as BlockedChannel[] | undefined) ?? []
)

/** 回滚结果以任务的 rolled_back 为准；任务创建前就被拒绝时什么都没变 */
const outcome = computed(() => {
  if (reapply.value && !rollbackFailed.value) return '角色没有重新加载，修改仍未生效。'
  const name = previous.value?.name
  if (rolesStore.activationError) return name ? `没有发生切换，${name}仍在运行。` : '没有发生切换。'
  if (!job.value) return ''
  if (rollbackFailed.value) return '现在没有伴侣在运行，请到诊断页查看。'
  if (job.value.rolled_back) return name ? `已经恢复${name}，暂存的消息会由${name}处理。` : '已经恢复原来的状态。'
  if (job.value.error?.code === 'ROLE_SWITCH_DRAIN_TIMEOUT') return name ? `${name}继续运行。` : ''
  return ''
})

async function afterSuccess() {
  if (reapply.value) {
    rolesStore.closeSwitch()
    await Promise.all([companionStore.load(), systemStore.fetchState()])
    feedback.success('角色已重新加载，修改已生效')
    return
  }
  const name = target.value?.name ?? rolesStore.activeRoleId ?? ''
  const roleId = rolesStore.activeRoleId
  rolesStore.closeSwitch()
  await Promise.all([companionStore.load(), systemStore.fetchState()])
  // 查看中的角色跟着换到新伴侣
  if (roleId && companionStore.isRegistered(roleId)) companionStore.view(roleId)
  feedback.success(name ? `现在陪着你的是${name}` : '切换完成')
  router.push('/companion/overview')
}

async function start() {
  if (!target.value) return
  const result = await rolesStore.activate(target.value.role_id)
  if (result === 'succeeded') await afterSuccess()
  else await Promise.all([companionStore.load(), systemStore.fetchState()])
}

function goDiagnostics() {
  rolesStore.closeSwitch()
  router.push('/diagnostics')
}

/** 刷新页面后，系统状态里有进行中的切换任务时接着显示进度（契约 §7 current_task） */
async function resumeIfRunning() {
  const task = systemStore.state?.current_task
  if (!task || task.kind !== 'role_activation' || task.status === 'succeeded' || task.status === 'failed') return
  if (rolesStore.activationPhase === 'running') return
  rolesStore.switchDialogRoleId = null
  rolesStore.switchDialogOpen = true
  const result = await rolesStore.resume(task, null)
  if (result === 'succeeded') await afterSuccess()
}

watch(() => systemStore.state?.current_task?.job_id, resumeIfRunning)

// 渠道能力随时可能变化：每次打开确认框都重读一次系统状态，不用旧值拦住或放行
watch(
  () => rolesStore.switchDialogOpen,
  open => {
    if (!open || rolesStore.activationPhase !== 'idle') return
    // 打开时就定下来：切换成功后目标也会变成 active，不能事后再判断
    reapply.value = target.value?.status === 'active'
    systemStore.fetchState()
  }
)

onMounted(() => {
  rolesStore.ensureLoaded()
  if (systemStore.state) resumeIfRunning()
  else systemStore.fetchState()
})
</script>

<style scoped>
.switch-dialog {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-height: 64px;
}

.switch-dialog__facts,
.switch-dialog__channels {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin: 0;
  padding-left: var(--spacing-lg);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.switch-dialog__hint {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
