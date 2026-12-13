<template>
  <StellaModal :visible="visible" :title="title" width="480px" :loading="submitting" @update:visible="close">
    <div v-if="role" class="delete-dialog">
      <p v-if="role.status === 'draft'" class="delete-dialog__text">
        草稿还没有启用过，没有任何记忆或联系人。删除后角色 ID 可以重新使用。
      </p>

      <template v-else>
        <StellaRadioGroup
          v-if="role.status !== 'retained'"
          v-model="policy"
          :options="POLICY_OPTIONS"
          aria-label="删除方式"
          :disabled="submitting"
        />
        <p v-if="policy === 'preserve'" class="delete-dialog__text">
          只删除角色包。她的记忆、联系人和关系会保留并锁定，角色库里会留下一张「包已删除」的卡片，以后导入原来的包可以恢复。
        </p>
        <template v-else>
          <p class="delete-dialog__text">
            永久删除「{{ role.name }}」的全部记忆、联系人、关系和对话，无法撤销。
            备份里的副本会继续保留，直到那份备份被删除或过期。
          </p>
          <p class="delete-dialog__label">输入角色 ID「{{ role.role_id }}」确认</p>
          <StellaInput v-model="confirmRoleId" aria-label="输入角色 ID 确认" :placeholder="role.role_id" :disabled="submitting" />
        </template>
      </template>

      <StellaInlineError v-if="error" :error="error" />
    </div>

    <template #footer>
      <StellaButton :disabled="submitting" @click="close(false)">取消</StellaButton>
      <StellaButton variant="danger" :loading="submitting" :disabled="!canSubmit" @click="submit">{{ confirmText }}</StellaButton>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { StellaButton, StellaInlineError, StellaInput, StellaModal, StellaRadioGroup, feedback } from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { rolesService, type DeletePolicy, type RegistryRole } from '@/api/roles'
import { useCompanionStore } from '@/stores/companion'
import { useRolesStore } from '@/stores/roles'

/**
 * 删除角色（N2 契约 §8，审查记录 §4 第 1 条）：
 * 默认只删包、保留并锁定数据；「同时永久删除数据」要输入 role_id 确认，并说明备份副本继续保留。
 * 草稿没有数据，直接删；「包已删除」的卡片只剩永久删除数据一项。运行中与内置角色不出现删除入口。
 */
const props = defineProps<{ visible: boolean; role: RegistryRole | null }>()
const emit = defineEmits<{ 'update:visible': [value: boolean] }>()

const rolesStore = useRolesStore()
const companionStore = useCompanionStore()

const POLICY_OPTIONS = [
  { label: '删除角色包，保留数据', value: 'preserve' },
  { label: '同时永久删除数据', value: 'purge' }
]

const policy = ref<DeletePolicy>('preserve')
const confirmRoleId = ref('')
const submitting = ref(false)
const error = ref<RequestFailure | null>(null)

const title = computed(() => {
  if (!props.role) return '删除角色'
  if (props.role.status === 'draft') return `删除草稿「${props.role.name}」`
  if (props.role.status === 'retained') return `永久删除「${props.role.name}」的数据`
  return `删除「${props.role.name}」`
})
const confirmText = computed(() => (policy.value === 'purge' ? '永久删除' : '删除'))
const canSubmit = computed(() => policy.value === 'preserve' || confirmRoleId.value.trim() === props.role?.role_id)

watch(
  () => props.visible,
  open => {
    if (!open) return
    policy.value = props.role?.status === 'retained' ? 'purge' : 'preserve'
    confirmRoleId.value = ''
    error.value = null
  }
)

async function submit() {
  const role = props.role
  if (!role) return
  submitting.value = true
  error.value = null
  try {
    const result = await rolesService.deleteRole(role.role_id, policy.value, confirmRoleId.value.trim())
    rolesStore.forgetAssets(role.role_id)
    await Promise.all([rolesStore.load(), companionStore.load()])
    emit('update:visible', false)
    if (result.data_retained) feedback.success(`已删除「${role.name}」的角色包，数据已保留`)
    else if (result.data_purged) feedback.success(`已永久删除「${role.name}」和她的数据`)
    else feedback.success(`已删除「${role.name}」`)
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    submitting.value = false
  }
}

function close(value: boolean) {
  if (value || submitting.value) return
  emit('update:visible', false)
}
</script>

<style scoped>
.delete-dialog {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.delete-dialog__text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.delete-dialog__label {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
