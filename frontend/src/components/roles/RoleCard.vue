<template>
  <StellaGlassCard padding="md" class="role-card" :class="`is-${role.status}`">
    <div class="role-card__head">
      <StellaAvatar :src="rolesStore.assetUrl(role.role_id, 'avatar')" :name="role.name" :size="40" />
      <div class="role-card__title">
        <p class="role-card__name">{{ role.name }}</p>
        <p class="role-card__meta">{{ meta }}</p>
      </div>
      <StellaDropdown v-if="menu.length" :items="menu" :label="`${role.name}的更多操作`" @select="onMenu" />
    </div>

    <div class="role-card__badges">
      <StellaBadge v-if="badge.status" :status="badge.status" :text="badge.text" />
      <StellaBadge v-else tone="neutral" :text="badge.text" />
      <StellaBadge v-if="role.pending_restart && role.status === 'active'" status="warning" text="待重启" />
      <StellaBadge tone="neutral" :text="SOURCE_TEXT[role.source]" />
    </div>

    <p v-if="role.description" class="role-card__description">{{ role.description }}</p>
    <p v-else-if="role.status === 'retained'" class="role-card__description">
      角色包已删除，记忆和联系人还保留着并已锁定。导入原来的包可以恢复，也可以永久删除这些数据。
    </p>
    <RoleIssueList v-if="role.status === 'blocked'" :issues="role.validation_issues" />

    <template #footer>
      <template v-if="role.status === 'active'">
        <StellaButton v-if="viewable" variant="text" @click="viewMemory">查看记忆</StellaButton>
        <RouteButton :to="studioPath" unavailable-text="角色工作室还没有开放">编辑</RouteButton>
        <StellaButton variant="primary" @click="enterHome">进入伴侣主页</StellaButton>
      </template>
      <template v-else-if="role.status === 'inactive'">
        <StellaButton v-if="viewable" variant="text" @click="viewMemory">查看记忆</StellaButton>
        <RouteButton v-if="role.editable" :to="studioPath" unavailable-text="角色工作室还没有开放">编辑</RouteButton>
        <StellaButton variant="primary" @click="rolesStore.requestSwitch(role.role_id)">启用</StellaButton>
      </template>
      <RouteButton v-else-if="role.status === 'draft'" :to="`/roles/${role.role_id}/generate`" variant="primary" unavailable-text="新建向导还没有开放">
        继续编辑
      </RouteButton>
      <RouteButton v-else-if="role.status === 'blocked' && role.editable" :to="studioPath" unavailable-text="角色工作室还没有开放">
        去修复
      </RouteButton>
      <StellaButton v-else-if="role.status === 'retained'" variant="primary" @click="emit('restore', role)">恢复</StellaButton>
    </template>
    <ExportRoleDialog v-if="exportOpen" v-model:visible="exportOpen" :role="role" />
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  StellaAvatar,
  StellaBadge,
  StellaButton,
  StellaDropdown,
  StellaGlassCard,
  type StellaDropdownItem,
  type StellaStatus
} from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import { type RegistryRole, type RoleSource, type RoleStatus } from '@/api/roles'
import { useCompanionStore } from '@/stores/companion'
import { useRolesStore } from '@/stores/roles'
import ExportRoleDialog from './ExportRoleDialog.vue'
import RoleIssueList from './RoleIssueList.vue'

/** 角色库卡片（规划 §5.3）。按钮按状态给，状态全部来自注册表，不在前端推断 */
const props = defineProps<{ role: RegistryRole }>()
const emit = defineEmits<{ delete: [role: RegistryRole]; restore: [role: RegistryRole] }>()

const router = useRouter()
const rolesStore = useRolesStore()
const companionStore = useCompanionStore()

const STATUS_BADGE: Record<RoleStatus, { text: string; status?: StellaStatus }> = {
  active: { text: '运行中', status: 'success' },
  inactive: { text: '未启用' },
  draft: { text: '草稿' },
  blocked: { text: '校验未通过', status: 'error' },
  retained: { text: '包已删除 · 数据保留', status: 'warning' }
}

const SOURCE_TEXT: Record<RoleSource, string> = { bundled: '内置', imported: '导入', created: '自建' }

const badge = computed(() => STATUS_BADGE[props.role.status])
const meta = computed(() => [props.role.version && `v${props.role.version}`, props.role.author].filter(Boolean).join(' · '))
const studioPath = computed(() => `/roles/${props.role.role_id}/studio`)

/** 只有登记过上下文的角色才能查看记忆（审查记录 §4 第 2 条）；D24 起每个角色一份数据，不再选范围 */
const viewable = computed(() => companionStore.isRegistered(props.role.role_id))

/** 运行中与内置的不能删（契约 §8）；草稿、包已删除的不能导出 */
const menu = computed<StellaDropdownItem[]>(() => {
  const items: StellaDropdownItem[] = []
  if (!['draft', 'retained'].includes(props.role.status)) items.push({ label: '导出 .sor', value: 'export' })
  if (props.role.status !== 'active' && props.role.source !== 'bundled') {
    items.push({ label: props.role.status === 'retained' ? '永久删除数据' : '删除', value: 'delete', danger: true })
  }
  return items
})

function viewMemory() {
  companionStore.view(props.role.role_id)
  router.push('/companion/memory')
}

function enterHome() {
  if (viewable.value) companionStore.view(props.role.role_id)
  router.push('/companion/overview')
}

/** D30 §5：导出先开对话框，有表情时可以选择带上表情包 */
const exportOpen = ref(false)

function onMenu(value: string) {
  if (value === 'export') exportOpen.value = true
  else if (value === 'delete') emit('delete', props.role)
}
</script>

<style scoped>
.role-card {
  height: 100%;
}

.role-card :deep(.stella-glass-card__body) {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: var(--spacing-md);
}

.role-card__head {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

.role-card__title {
  flex: 1;
  min-width: 0;
}

.role-card__name {
  margin: 0;
  overflow: hidden;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  white-space: nowrap;
  text-overflow: ellipsis;
  color: var(--color-text-primary);
}

.role-card__meta {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.role-card__badges {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
}

.role-card__description {
  display: -webkit-box;
  margin: 0;
  overflow: hidden;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.role-card.is-retained .role-card__name,
.role-card.is-draft .role-card__name {
  color: var(--color-text-secondary);
}
</style>
