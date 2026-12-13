<template>
  <div class="role-library">
    <div class="role-library__toolbar">
      <p class="role-library__summary">{{ summary }}</p>
      <StellaButton :icon="Upload" @click="openImport(null)">导入角色包</StellaButton>
      <RouteButton to="/roles/new" variant="primary" unavailable-text="新建向导还没有开放">新建角色</RouteButton>
    </div>

    <div v-if="rolesStore.loading && !rolesStore.loaded" class="role-library__grid">
      <StellaGlassCard v-for="index in 3" :key="index" padding="md"><StellaSkeleton :rows="4" /></StellaGlassCard>
    </div>
    <StellaInlineError v-else-if="rolesStore.error && !rolesStore.loaded" :error="rolesStore.error" :retry="rolesStore.load" />
    <StellaEmpty
      v-else-if="!rolesStore.items.length"
      illustration="role"
      title="角色库是空的"
      description="导入一个角色包，或者自己新建一个。"
    />
    <template v-else>
      <StellaInlineError v-if="rolesStore.error" :error="rolesStore.error" :retry="rolesStore.load" />
      <ul class="role-library__grid">
        <li v-for="role in ordered" :key="role.role_id">
          <RoleCard :role="role" @delete="openDelete" @restore="openImport(role.role_id)" />
        </li>
        <!-- 只有内置角色时，引导新建第一个自己的角色（规划 §5.3） -->
        <li v-if="onlyBundled" class="role-library__create">
          <p class="role-library__create-title">新建你的第一个角色</p>
          <p class="role-library__create-text">从一句话描述开始，人设、说话方式和作息可以让 AI 帮你起草。</p>
          <RouteButton to="/roles/new" unavailable-text="新建向导还没有开放">新建角色</RouteButton>
        </li>
      </ul>
    </template>

    <ImportRoleDialog v-model:visible="importVisible" :restore-role-id="restoreRoleId" :initial-file="initialFile" />
    <DeleteRoleDialog v-model:visible="deleteVisible" :role="deleteTarget" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { Upload } from '@element-plus/icons-vue'
import { StellaButton, StellaEmpty, StellaGlassCard, StellaInlineError, StellaSkeleton, feedback } from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import DeleteRoleDialog from '@/components/roles/DeleteRoleDialog.vue'
import ImportRoleDialog from '@/components/roles/ImportRoleDialog.vue'
import RoleCard from '@/components/roles/RoleCard.vue'
import type { RegistryRole, RoleStatus } from '@/api/roles'
import { useCompanionStore } from '@/stores/companion'
import { useDesktopHostStore } from '@/stores/desktopHost'
import { useRolesStore } from '@/stores/roles'

/**
 * 角色库 `/roles`（规划 §5.3，N2 契约 §7 / §8）。启用走顶栏的全局切换弹窗（rolesStore.requestSwitch）。
 */
const rolesStore = useRolesStore()
const companionStore = useCompanionStore()

const ORDER: Record<RoleStatus, number> = { active: 0, inactive: 1, draft: 2, blocked: 3, retained: 4 }

const ordered = computed(() => [...rolesStore.items].sort((a, b) => ORDER[a.status] - ORDER[b.status]))
const onlyBundled = computed(() => rolesStore.items.every(role => role.source === 'bundled'))
const summary = computed(() => {
  if (!rolesStore.loaded) return ''
  const usable = rolesStore.activatable.length
  return `共 ${rolesStore.items.length} 个角色，${usable} 个可以启用`
})

const importVisible = ref(false)
const restoreRoleId = ref<string | null>(null)
const deleteVisible = ref(false)
const deleteTarget = ref<RegistryRole | null>(null)

function openImport(roleId: string | null) {
  restoreRoleId.value = roleId
  initialFile.value = null
  importVisible.value = true
}

// 桌面端双击 .sor：宿主把文件转过来，逐个预先选好打开导入对话框，仍由用户确认（F14）
const host = useDesktopHostStore()
const initialFile = ref<File | null>(null)

function openNextHostImport() {
  if (importVisible.value || !host.pendingImports.length) return
  const next = host.takeNextImport()
  if (!next) return
  restoreRoleId.value = null
  initialFile.value = next
  importVisible.value = true
}

watch(() => host.pendingImports, openNextHostImport)
watch(importVisible, visible => {
  if (!visible) openNextHostImport()
})
watch(
  () => host.importError,
  message => {
    if (!message) return
    feedback.error(message)
    host.clearImportError()
  },
  { immediate: true }
)

function openDelete(role: RegistryRole) {
  deleteTarget.value = role
  deleteVisible.value = true
}

onMounted(() => {
  openNextHostImport()
  rolesStore.load()
  // 「查看记忆」要知道哪些角色有上下文绑定
  if (!companionStore.loaded && !companionStore.loading) companionStore.load()
})
</script>

<style scoped>
.role-library {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xl);
}

.role-library__toolbar {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.role-library__summary {
  flex: 1;
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}

/* 1280 宽下每行 3 张（规划 §5.3） */
.role-library__grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--spacing-lg);
  margin: 0;
  padding: 0;
  list-style: none;
}

.role-library__create {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  justify-content: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-lg);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
}

.role-library__create-title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.role-library__create-text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
