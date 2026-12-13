<template>
  <!-- 每次打开都重读范围列表：导入数据、渠道收到第一条消息都会新增范围，只在首次挂载时读会看不到 -->
  <StellaPopover :width="360" placement="bottom" trigger="click" @show="companionStore.load()">
    <template #reference>
      <StellaButton size="lg" class="companion-switcher__trigger" :aria-label="`当前伴侣：${activeLabel}，点击切换伴侣或查看的角色`">
        <StellaAvatar :src="active?.avatar" :name="active?.name ?? '?'" :size="32" />
        <span class="companion-switcher__text">
          <span class="companion-switcher__name">{{ activeLabel }}</span>
          <StellaStatusLight :status="activeStatus.status" :label="activeStatus.label" />
        </span>
      </StellaButton>
    </template>

    <div class="companion-switcher__panel">
      <!-- 切换运行中的伴侣（规划 §5.2）：列出可启用的角色，当前项打钩；确认与进度在全局切换弹窗里 -->
      <p class="companion-switcher__section">切换伴侣</p>
      <StellaInlineError v-if="rolesStore.error && !rolesStore.loaded" :error="rolesStore.error" :retry="rolesStore.load" />
      <StellaEmpty v-else-if="rolesStore.loaded && !rolesStore.activatable.length" size="sm" title="角色库里没有可以启用的角色" />
      <ul v-else class="companion-switcher__list">
        <li v-for="role in rolesStore.activatable" :key="role.role_id">
          <StellaButton
            variant="ghost"
            class="companion-switcher__option"
            :aria-current="role.status === 'active' ? 'true' : undefined"
            @click="role.status !== 'active' && rolesStore.requestSwitch(role.role_id)"
          >
            <StellaAvatar :src="rolesStore.assetUrl(role.role_id, 'avatar')" :name="role.name" :size="24" />
            <span class="companion-switcher__role-name">{{ role.name }}</span>
            <span class="companion-switcher__version">v{{ role.version }}</span>
            <ElIcon v-if="role.status === 'active'" class="companion-switcher__check" aria-label="运行中"><Check /></ElIcon>
          </StellaButton>
        </li>
      </ul>
      <RouteButton to="/roles" size="sm" variant="text">管理角色库</RouteButton>

      <p class="companion-switcher__section">查看哪个角色的数据</p>

      <StellaSpinner v-if="companionStore.loading" show-label label="正在读取角色" />
      <StellaInlineError v-else-if="companionStore.error" :error="companionStore.error" :retry="companionStore.load" />
      <StellaEmpty v-else-if="!companionStore.contexts.length" size="sm" title="还没有注册任何角色" />

      <ul v-else class="companion-switcher__list">
        <li v-for="binding in companionStore.contexts" :key="binding.role_id" class="companion-switcher__role">
          <!-- D24：同一角色只有一份数据，只按角色选，没有范围按钮 -->
          <StellaButton
            variant="ghost"
            class="companion-switcher__option"
            :aria-pressed="isViewing(binding.role_id)"
            :aria-label="`查看 ${roleDisplay(binding.role_id).name} 的数据`"
            @click="companionStore.view(binding.role_id)"
          >
            <StellaAvatar :src="roleDisplay(binding.role_id).avatar" :name="roleDisplay(binding.role_id).name" :size="24" />
            <span class="companion-switcher__role-name">{{ roleDisplay(binding.role_id).name }}</span>
            <StellaBadge v-if="binding.role_id === companionStore.activeRoleId" status="success" text="运行中" />
            <ElIcon v-if="isViewing(binding.role_id)" class="companion-switcher__check" aria-label="查看中"><Check /></ElIcon>
          </StellaButton>
        </li>
      </ul>

      <p class="companion-switcher__note">
        查看别的角色的数据不会换掉正在运行的伴侣。
      </p>
    </div>
  </StellaPopover>
</template>

<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { ElIcon } from 'element-plus'
import { Check } from '@element-plus/icons-vue'
import {
  StellaAvatar,
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaInlineError,
  StellaPopover,
  StellaSpinner,
  StellaStatusLight
} from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import { roleDisplay, useCompanionStore } from '@/stores/companion'
import { useRoleContextStore } from '@/stores/roleContext'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'

/**
 * 顶栏「当前伴侣」：合并了原来两份 RoleContextSwitcher（顶栏下拉、侧栏抽屉）。
 * 触发按钮展示运行中的伴侣；面板上半切换运行中的伴侣，下半切换查看中的角色（规划 §5.2 的两个概念）。
 */
const companionStore = useCompanionStore()
const roleContextStore = useRoleContextStore()
const rolesStore = useRolesStore()
const systemStore = useSystemStore()

const active = computed(() =>
  typeof companionStore.activeRoleId === 'string' ? roleDisplay(companionStore.activeRoleId) : null
)

const activeLabel = computed(() => {
  if (active.value) return active.value.name
  if (companionStore.activeRoleId === null) return '没有运行中的伴侣'
  return '运行中的伴侣未知'
})

const activeStatus = computed<{ status: 'ok' | 'offline' | 'unknown' | 'error'; label: string }>(() => {
  if (companionStore.error) return { status: 'error', label: '读取失败' }
  // 切换与回滚都失败后后端报告角色不可用（N2 契约 §6），不显示成普通的「未运行」
  if (systemStore.state?.onboarding.role_ready === false) return { status: 'error', label: '不可用' }
  if (companionStore.activeRoleId === undefined) return { status: 'unknown', label: '后端未提供' }
  if (companionStore.activeRoleId === null) return { status: 'offline', label: '未运行' }
  return { status: 'ok', label: '运行中' }
})

function isViewing(roleId: string) {
  return roleContextStore.context?.role_id === roleId
}

onMounted(() => {
  if (!companionStore.loaded) companionStore.load()
  rolesStore.ensureLoaded()
})
</script>

<style scoped>
.companion-switcher__trigger {
  padding-left: var(--spacing-xs);
}

.companion-switcher__trigger :deep(> span) {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.companion-switcher__text {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  line-height: var(--line-height-tight);
}

.companion-switcher__name {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-primary);
}

.companion-switcher__text :deep(.stella-status-light) {
  font-size: var(--font-size-small);
}

.companion-switcher__panel {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.companion-switcher__section {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.companion-switcher__list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  margin: 0;
  padding: 0;
  list-style: none;
}

.companion-switcher__role {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.companion-switcher__role-name {
  flex: 1;
  color: var(--color-text-primary);
}

.companion-switcher__option {
  width: 100%;
  justify-content: flex-start;
  text-align: left;
}

.companion-switcher__option :deep(> span) {
  display: flex;
  flex: 1;
  align-items: center;
  gap: var(--spacing-sm);
}

.companion-switcher__version {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.companion-switcher__check {
  color: var(--color-primary-cyan);
}

.companion-switcher__note {
  margin: 0;
  padding-top: var(--spacing-sm);
  border-top: 1px solid var(--glass-border);
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}
</style>
