<template>
  <form class="basic-info" novalidate @submit.prevent="save">
    <div class="basic-info__field">
      <span class="basic-info__label">显示名 <span class="basic-info__required">必填</span></span>
      <StellaInput v-model="form.name" aria-label="显示名" :maxlength="256" :error="nameError" :disabled="saving" />
    </div>
    <div class="basic-info__field">
      <span class="basic-info__label">作者</span>
      <StellaInput v-model="form.author" aria-label="作者" :maxlength="200" :disabled="saving" />
    </div>
    <div class="basic-info__field">
      <span class="basic-info__label">简介</span>
      <StellaTextarea v-model="form.description" aria-label="简介" :rows="4" :maxlength="10000" show-count :disabled="saving" />
    </div>

    <!-- 角色 ID 与版本号不能在这里改（N2 契约：PATCH 只接受展示元数据） -->
    <StellaKeyValue :items="readonlyItems" :columns="2" />

    <StellaInlineError v-if="error" :error="error" />

    <div class="basic-info__actions">
      <span class="basic-info__status">{{ dirty ? '有未保存的修改' : '' }}</span>
      <StellaButton variant="primary" native-type="submit" :loading="saving" :disabled="!dirty">保存</StellaButton>
    </div>
  </form>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  StellaButton,
  StellaInlineError,
  StellaInput,
  StellaKeyValue,
  StellaTextarea,
  feedback,
  type StellaKeyValueItem
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type RoleDetail } from '@/api/roleStudio'

/** 基本信息（规划 §5.4）：显示名、作者、简介，保存即时生效，不需要重新加载角色 */
const props = defineProps<{ role: RoleDetail }>()
const emit = defineEmits<{ saved: []; 'update:dirty': [value: boolean] }>()

const form = reactive({ name: '', author: '', description: '' })
const saving = ref(false)
const submitted = ref(false)
const error = ref<RequestFailure | null>(null)

function reset() {
  form.name = props.role.name
  form.author = props.role.author ?? ''
  form.description = props.role.description ?? ''
  submitted.value = false
}

watch(() => props.role, reset, { immediate: true })

const dirty = computed(
  () => form.name !== props.role.name || form.author !== (props.role.author ?? '') || form.description !== (props.role.description ?? '')
)
watch(dirty, value => emit('update:dirty', value))

const nameError = computed(() => (submitted.value && !form.name.trim() ? '显示名不能为空' : undefined))

const readonlyItems = computed<StellaKeyValueItem[]>(() => [
  { label: '角色 ID', value: props.role.role_id, mono: true, copyable: true },
  { label: '版本', value: props.role.version }
])

async function save() {
  submitted.value = true
  if (!form.name.trim()) return
  saving.value = true
  error.value = null
  try {
    const result = await roleStudioService.patchRole(props.role.role_id, {
      name: form.name.trim(),
      author: form.author.trim(),
      description: form.description
    })
    feedback.success(result.applied ? '已保存并生效' : '已保存')
    emit('saved')
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    saving.value = false
  }
}

defineExpose({ dirty })
</script>

<style scoped>
.basic-info {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 640px;
}

.basic-info__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.basic-info__label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.basic-info__required {
  margin-left: var(--spacing-xs);
  color: var(--color-text-tertiary);
}

.basic-info__actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.basic-info__status {
  flex: 1;
  font-size: var(--font-size-small);
  color: var(--color-warning);
}
</style>
