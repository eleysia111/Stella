<template>
  <StellaModal :visible="visible" :title="title" width="520px" :loading="submitting || activationRunning" @update:visible="close">
    <div class="import-dialog">
      <template v-if="!result">
        <StellaUpload v-model="file" :accept="ROLE_PACKAGE_ACCEPT" :max-size="ROLE_PACKAGE_MAX_BYTES" :disabled="submitting" />

        <StellaCheckbox
          v-model="restore"
          label="这是已删除角色的原包，恢复保留的数据"
          :disabled="submitting || Boolean(restoreRoleId)"
        />
        <template v-if="restore">
          <p class="import-dialog__note">
            只有原来那个角色的包才能恢复。恢复后角色回到「未启用」，原来的记忆、联系人和关系重新可以查看，不会自动启用。
          </p>
          <p class="import-dialog__label">输入角色 ID 确认</p>
          <StellaInput
            v-model="confirmRoleId"
            aria-label="输入角色 ID 确认"
            :placeholder="restoreRoleId ?? '例如 star-viewer'"
            :disabled="submitting"
          />
        </template>

        <p v-if="submitting" class="import-dialog__note">正在导入，带表情包的角色包要一两分钟。</p>
        <StellaInlineError v-if="error" :error="error" />
        <RoleIssueList v-if="issues.length" :issues="issues" />
      </template>

      <template v-else-if="activationRunning">
        <StellaSpinner show-label :label="rolesStore.activationJob?.stage_label || '正在启用角色'" />
      </template>

      <template v-else-if="activationFailed">
        <StellaInlineError :error="rolesStore.activationError" :retry="activateImported" />
        <RoleIssueList v-if="activationIssues.length" :issues="activationIssues" />
      </template>

      <template v-else>
        <StellaAlert
          type="success"
          :title="result.package_restored ? '角色包已恢复。' : '角色卡已导入。'"
          :description="autoActivate ? '正在准备启用。' : '可以在角色库中启用。'"
        />
        <StellaAlert
          v-if="stickersNotImported"
          type="warning"
          title="表情包没导进来。"
          description="角色已经导入，可以再导入一次这个角色包把表情补上。"
        />
        <StellaKeyValue :items="resultItems" />
      </template>
    </div>

    <template #footer>
      <template v-if="!result">
        <StellaButton :disabled="submitting" @click="close(false)">取消</StellaButton>
        <StellaButton variant="primary" :loading="submitting" :disabled="!canSubmit" @click="submit">
          {{ restore ? '恢复' : '导入' }}
        </StellaButton>
      </template>
      <template v-else-if="activationRunning">
        <StellaButton disabled>正在启用</StellaButton>
      </template>
      <template v-else-if="activationFailed">
        <StellaButton @click="close(false)">关闭</StellaButton>
        <StellaButton variant="primary" @click="activateImported">重试启用</StellaButton>
      </template>
      <template v-else>
        <StellaButton @click="close(false)">稍后</StellaButton>
        <StellaButton v-if="!autoActivate" variant="primary" @click="activateNow">立即启用</StellaButton>
        <StellaButton v-else variant="primary" @click="complete">进入 Stella</StellaButton>
      </template>
    </template>
  </StellaModal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaCheckbox,
  StellaInlineError,
  StellaInput,
  StellaKeyValue,
  StellaModal,
  StellaSpinner,
  StellaUpload,
  type StellaKeyValueItem
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { ROLE_PACKAGE_ACCEPT, ROLE_PACKAGE_MAX_BYTES, rolesService, type ImportRoleResult, type RoleValidationIssue } from '@/api/roles'
import { useRolesStore } from '@/stores/roles'
import RoleIssueList from './RoleIssueList.vue'

/**
 * 导入角色包（规划 §5.3）与恢复保留数据（N2 契约 §7 import / §8）。
 * 前端只校验扩展名和大小，包里缺什么由后端逐项给出（error.details.issues）。
 * 从「包已删除」的卡片打开时 restoreRoleId 有值：直接进入恢复模式，仍要求手动输入角色 ID 确认。
 * 桌面端双击 .sor 打开时 initialFile 有值：预先选好文件，仍由用户确认后才导入（F14）。
 */
const props = withDefaults(defineProps<{ visible: boolean; restoreRoleId?: string | null; initialFile?: File | null; autoActivate?: boolean }>(), { autoActivate: false })
const emit = defineEmits<{ 'update:visible': [value: boolean]; activated: [] }>()

const rolesStore = useRolesStore()

const file = ref<File | null>(null)
const restore = ref(false)
const confirmRoleId = ref('')
const submitting = ref(false)
const error = ref<RequestFailure | null>(null)
const result = ref<ImportRoleResult | null>(null)

const title = computed(() => (props.restoreRoleId ? `恢复「${props.restoreRoleId}」` : '导入角色包'))
const activationRunning = computed(() => props.autoActivate && rolesStore.activationPhase === 'running')
const activationFailed = computed(() => props.autoActivate && rolesStore.activationPhase === 'failed')
const activationIssues = computed(() => (rolesStore.activationError?.details?.issues as RoleValidationIssue[] | undefined) ?? [])
const canSubmit = computed(() => Boolean(file.value) && (!restore.value || confirmRoleId.value.trim() !== ''))
const issues = computed(() => (error.value?.details?.issues as RoleValidationIssue[] | undefined) ?? [])

const resultItems = computed<StellaKeyValueItem[]>(() => {
  const role = result.value?.role
  return [
    { label: '名称', value: role?.name },
    { label: '角色 ID', value: role?.role_id ?? result.value?.role_id, mono: true },
    { label: '版本', value: role?.version },
    { label: '作者', value: role?.author },
    { label: '文件数', value: result.value?.file_count },
    ...(stickerLine.value ? [{ label: '表情包', value: stickerLine.value }] : [])
  ]
})

/** D30 §5：包里带了表情时显示「导入 N 张，重复 M 张，跳过 K 张」 */
const stickerLine = computed(() => {
  const stickers = result.value?.stickers
  if (!stickers) return ''
  const parts = [`导入 ${stickers.imported} 张`]
  if (stickers.duplicate) parts.push(`已有 ${stickers.duplicate} 张`)
  if (stickers.skipped) parts.push(`图片损坏跳过 ${stickers.skipped} 张`)
  return parts.join('，')
})
const stickersNotImported = computed(() =>
  Boolean(result.value?.details?.warnings?.some(warning => warning.code === 'STICKERS_NOT_IMPORTED'))
)

watch(
  () => props.visible,
  open => {
    if (!open) return
    file.value = props.initialFile ?? null
    restore.value = Boolean(props.restoreRoleId)
    confirmRoleId.value = ''
    error.value = null
    result.value = null
    rolesStore.resetActivation()
  }
)

async function submit() {
  if (!file.value) return
  submitting.value = true
  error.value = null
  try {
    result.value = await rolesService.importPackage(file.value, {
      restoreRetainedData: restore.value,
      confirmRoleId: confirmRoleId.value.trim()
    })
    await rolesStore.load()
    if (props.autoActivate) await activateImported()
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

function activateNow() {
  const roleId = result.value?.role?.role_id ?? result.value?.role_id
  emit('update:visible', false)
  if (roleId) rolesStore.requestSwitch(roleId)
}

async function activateImported() {
  const roleId = result.value?.role?.role_id ?? result.value?.role_id
  if (!roleId) return
  const phase = await rolesStore.activate(roleId)
  if (phase === 'succeeded' && props.autoActivate) complete()
}

function complete() {
  emit('update:visible', false)
  emit('activated')
}
</script>

<style scoped>
.import-dialog {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.import-dialog__label {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.import-dialog__note {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}
</style>
