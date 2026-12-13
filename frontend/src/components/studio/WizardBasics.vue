<template>
  <form class="wizard-basics" novalidate @submit.prevent="submit">
    <div class="wizard-basics__field">
      <span class="wizard-basics__label">显示名 <span class="wizard-basics__required">必填</span></span>
      <StellaInput v-model="form.name" aria-label="显示名" :maxlength="256" :error="nameError" :disabled="busy || locked" />
    </div>

    <div class="wizard-basics__field">
      <span class="wizard-basics__label">角色 ID <span class="wizard-basics__required">必填，创建后不能改</span></span>
      <StellaInput
        v-model="form.roleId"
        aria-label="角色 ID"
        placeholder="小写字母、数字、下划线或连字符，例如 star-viewer"
        :maxlength="64"
        :error="idError"
        :disabled="busy || locked"
        @update:model-value="idTouched = true"
      />
      <p v-if="checking" class="wizard-basics__hint">正在检查…</p>
      <p v-else-if="check?.valid" class="wizard-basics__hint is-ok">可以使用</p>
      <p v-else-if="check && !check.valid && check.suggestion" class="wizard-basics__hint">
        可以用「{{ check.suggestion }}」
        <StellaButton size="sm" variant="text" @click="useSuggestion">使用这个</StellaButton>
      </p>
      <StellaInlineError v-if="checkError" :error="checkError" :retry="runCheck" />
    </div>

    <div class="wizard-basics__field">
      <span class="wizard-basics__label">一句话简介</span>
      <StellaTextarea v-model="form.description" aria-label="一句话简介" :rows="2" :maxlength="10000" :disabled="busy" />
    </div>

    <div class="wizard-basics__field">
      <span class="wizard-basics__label">作者</span>
      <StellaInput v-model="form.author" aria-label="作者" :maxlength="200" :disabled="busy" />
    </div>

    <StellaInlineError v-if="error" :error="error" />
  </form>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { StellaButton, StellaInlineError, StellaInput, StellaTextarea } from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type RoleDetail, type RoleIdCheck } from '@/api/roleStudio'
import type { RegistryRole } from '@/api/roles'

/**
 * 向导第 1 步（规划 §5.6）。角色 ID 根据显示名给建议，可改；格式与查重都以后端预检为准（N3 validate-id）。
 * 草稿已经创建后再回到这一步：显示名与 ID 锁定（ID 不可改，显示名到工作室改），简介与作者可以改。
 */
const props = defineProps<{ draft: RoleDetail | null }>()

const CHECK_DEBOUNCE_MS = 300

const form = reactive({ name: '', roleId: '', description: '', author: '' })
const idTouched = ref(false)
const submitted = ref(false)
const busy = ref(false)
const error = ref<RequestFailure | null>(null)
const check = ref<RoleIdCheck | null>(null)
const checking = ref(false)
const checkError = ref<RequestFailure | null>(null)
let timer: ReturnType<typeof setTimeout> | null = null
let controller: AbortController | null = null

const locked = computed(() => Boolean(props.draft))

watch(
  () => props.draft,
  draft => {
    if (!draft) return
    form.name = draft.name
    form.roleId = draft.role_id
    form.description = draft.description ?? ''
    form.author = draft.author ?? ''
  },
  { immediate: true }
)

/** 只取显示名里的 ASCII 字母数字做建议；纯中文名给不出建议时留空，让用户自己填 */
function suggestId(name: string) {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^-|-$/g, '')
    .slice(0, 64)
}

watch(
  () => form.name,
  name => {
    if (!locked.value && !idTouched.value) form.roleId = suggestId(name)
  }
)

async function runCheck() {
  controller?.abort()
  const roleId = form.roleId.trim()
  check.value = null
  checkError.value = null
  if (!roleId || locked.value) return
  controller = new AbortController()
  const { signal } = controller
  checking.value = true
  try {
    check.value = await roleStudioService.checkRoleId(roleId, signal)
  } catch (failure) {
    if (!isCanceled(failure)) checkError.value = requestFailure(failure)
  } finally {
    if (!signal.aborted) checking.value = false
  }
}

watch(
  () => form.roleId,
  () => {
    if (timer) clearTimeout(timer)
    timer = setTimeout(runCheck, CHECK_DEBOUNCE_MS)
  }
)

function useSuggestion() {
  if (!check.value?.suggestion) return
  idTouched.value = true
  form.roleId = check.value.suggestion
}

const nameError = computed(() => (submitted.value && !form.name.trim() ? '显示名不能为空' : undefined))
const idError = computed(() => {
  if (locked.value) return undefined
  if (submitted.value && !form.roleId.trim()) return '角色 ID 不能为空'
  if (check.value && !check.value.valid) return check.value.reason ?? '这个 ID 不能用'
  return undefined
})

/** 第 1 步完成：没有草稿时创建草稿；已有草稿时只更新简介与作者。返回草稿，失败返回 null */
async function submit(): Promise<RegistryRole | null> {
  submitted.value = true
  error.value = null
  if (!form.name.trim() || (!locked.value && (!form.roleId.trim() || check.value?.valid === false))) return null
  busy.value = true
  try {
    if (props.draft) {
      const changed = form.description !== (props.draft.description ?? '') || form.author !== (props.draft.author ?? '')
      if (changed) {
        const result = await roleStudioService.patchRole(props.draft.role_id, { description: form.description, author: form.author.trim() })
        return result.role
      }
      return props.draft
    }
    return await roleStudioService.createDraft({
      name: form.name.trim(),
      role_id: form.roleId.trim(),
      description: form.description,
      author: form.author.trim()
    })
  } catch (failure) {
    error.value = requestFailure(failure)
    return null
  } finally {
    busy.value = false
  }
}

onBeforeUnmount(() => {
  if (timer) clearTimeout(timer)
  controller?.abort()
})

defineExpose({ submit, busy })
</script>

<style scoped>
.wizard-basics {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 640px;
}

.wizard-basics__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.wizard-basics__label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.wizard-basics__required {
  margin-left: var(--spacing-xs);
  color: var(--color-text-tertiary);
}

.wizard-basics__hint {
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.wizard-basics__hint.is-ok {
  color: var(--color-success);
}
</style>
