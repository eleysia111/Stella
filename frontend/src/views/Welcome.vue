<template>
  <div class="welcome-page">
    <header class="welcome-page__intro">
      <h1>欢迎使用 Stella</h1>
      <p>Stella 本身不带角色。可以导入别人发布的角色卡，或者自己新建一个。</p>
    </header>

    <StellaAlert
      type="info"
      title="新建角色前，请先在「供应商」配好模型。"
      description="导入角色卡不需要模型。"
    >
      <template #actions>
        <StellaButton size="sm" variant="text" @click="router.push('/providers')">前往供应商</StellaButton>
      </template>
    </StellaAlert>

    <div class="welcome-page__choices">
      <StellaGlassCard title="导入角色卡" padding="lg" hoverable>
        <p class="welcome-page__description">选择别人分享的角色卡，导入校验通过后会自动启用。</p>
        <StellaButton variant="primary" :disabled="busy" :loading="importOpen" @click="importOpen = true">
          选择角色卡
        </StellaButton>
      </StellaGlassCard>

      <StellaGlassCard title="新建角色" padding="lg" hoverable>
        <p class="welcome-page__description">从基本信息开始，完成设定后自动启用。</p>
        <StellaButton :disabled="busy" @click="router.push('/roles/new')">开始新建</StellaButton>
      </StellaGlassCard>
    </div>

    <StellaGlassCard v-if="existingRoles.length" title="启用已有角色" padding="lg">
      <p class="welcome-page__description">这些角色已经在角色库里，还没有启用。</p>
      <ul class="welcome-page__roles">
        <li v-for="role in existingRoles" :key="role.role_id" class="welcome-page__role">
          <span>{{ role.name }}</span>
          <StellaButton
            size="sm"
            :disabled="busy && activatingId !== role.role_id"
            :loading="busy && activatingId === role.role_id"
            @click="activateExisting(role.role_id)"
          >
            启用
          </StellaButton>
        </li>
      </ul>
      <StellaInlineError
        v-if="activatingId && rolesStore.activationPhase === 'failed'"
        :error="rolesStore.activationError"
        :retry="() => activateExisting(activatingId as string)"
      />
    </StellaGlassCard>

    <StellaAlert type="warning" title="同一个微信只交给一个 Stella。" />

    <StellaEmpty v-if="empty" title="还没有角色" description="导入角色卡或新建一个角色后，就可以开始使用 Stella。" />

    <ImportRoleDialog v-model:visible="importOpen" auto-activate @activated="finishSetup" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { StellaAlert, StellaButton, StellaEmpty, StellaGlassCard, StellaInlineError } from '@/components/ui'
import ImportRoleDialog from '@/components/roles/ImportRoleDialog.vue'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'
import { useRoleContextStore } from '@/stores/roleContext'

const router = useRouter()
const rolesStore = useRolesStore()
const systemStore = useSystemStore()
const roleContextStore = useRoleContextStore()
const importOpen = ref(false)
const busy = computed(() => rolesStore.activationPhase === 'running')
const empty = computed(() => systemStore.setupRequired && !rolesStore.items.length && !rolesStore.loading)
/** 导入后没点启用、或从生成链建好的角色：在角色库里但还没启用，这里直接启用 */
const existingRoles = computed(() => rolesStore.items.filter(role => role.status === 'inactive'))
const activatingId = ref<string | null>(null)

onMounted(() => {
  void rolesStore.load()
})

async function activateExisting(roleId: string) {
  activatingId.value = roleId
  const phase = await rolesStore.activate(roleId)
  if (phase === 'succeeded') await finishSetup()
}

async function finishSetup() {
  await systemStore.fetchState()
  if (!systemStore.setupRequired) {
    const roleId = rolesStore.activeRoleId
    if (roleId) roleContextStore.setContext({ role_id: roleId })
    await router.replace('/')
  }
}

</script>

<style scoped>
.welcome-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 960px;
  margin: 0 auto;
}

.welcome-page__intro {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.welcome-page__intro h1,
.welcome-page__intro p {
  margin: 0;
}

.welcome-page__intro h1 {
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
}

.welcome-page__intro p {
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}

.welcome-page__choices {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-lg);
}

.welcome-page__roles {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin: var(--spacing-md) 0 0;
  padding: 0;
  list-style: none;
}

.welcome-page__role {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  font-size: var(--font-size-body);
}

.welcome-page__description {
  margin: 0;
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}

@media (max-width: 720px) {
  .welcome-page__choices {
    grid-template-columns: 1fr;
  }
}
</style>
