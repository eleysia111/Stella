<template>
  <StellaAlert
    v-if="files === undefined"
    type="warning"
    title="读不到这个角色的世界文件清单"
    description="后端没有返回可编辑的世界文件（world_files），这里不猜文件名。"
  />
  <StellaEmpty v-else-if="!files.length" size="sm" title="这个角色包里没有世界文件" />
  <div v-else class="studio-world">
    <nav class="studio-world__files" aria-label="世界文件">
      <StellaButton
        v-for="file in files"
        :key="file"
        :variant="file === current ? 'secondary' : 'ghost'"
        class="studio-world__file"
        :aria-current="file === current ? 'true' : undefined"
        @click="select(file)"
      >
        {{ FILE_LABELS[file] ?? file }}
        <span class="studio-world__file-name">{{ file }}.yaml</span>
      </StellaButton>
    </nav>

    <div class="studio-world__editor">
      <!-- key 随文件变化：每个文件各自读取，互不串内容 -->
      <DocEditor
        :key="current"
        :role-id="roleId"
        kind="world"
        :file="current"
        language="yaml"
        :label="`${FILE_LABELS[current] ?? current}（${current}.yaml）`"
        :role-status="roleStatus"
        @saved="onSaved"
        @update:dirty="onDirty"
      >
        <template #actions>
          <StellaButton :loading="strictRunning" @click="runStrict">严格校验</StellaButton>
        </template>
      </DocEditor>

      <template v-if="strict">
        <StellaAlert
          :type="strict.valid ? 'success' : 'error'"
          :title="strict.valid ? '严格校验通过（检查的是已保存的全部世界文件）' : '严格校验没有通过'"
        />
        <StellaKeyValue v-if="statistics.length" :items="statistics" :columns="3" />
        <StudioIssueList :issues="strictIssues" :revealable="false" label="严格校验的问题" />
      </template>
      <StellaInlineError v-if="strictError" :error="strictError" :retry="runStrict" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaEmpty,
  StellaInlineError,
  StellaKeyValue,
  feedback,
  type StellaKeyValueItem
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type SaveOutcome, type StrictValidationResult } from '@/api/roleStudio'
import DocEditor from './DocEditor.vue'
import StudioIssueList from './StudioIssueList.vue'

/**
 * 世界设定（规划 §5.4）：左侧文件列表以后端给的清单为准，右侧 YAML 编辑器。
 * 「校验」检查当前编辑器里的内容；「严格校验」检查的是已保存的整套世界文件之间的引用关系。
 */
const props = defineProps<{ roleId: string; files: string[] | undefined; roleStatus: 'active' | 'draft' | 'other' }>()
const emit = defineEmits<{ saved: [outcome: SaveOutcome]; 'update:dirty': [value: boolean] }>()

const FILE_LABELS: Record<string, string> = {
  world: '世界与地点',
  activities: '日常活动',
  festivals: '节日',
  culture_festival: '文化祭',
  mates: '身边的人',
  schedule: '日常作息',
  places: '地点'
}

const STAT_LABELS: Record<string, string> = { activities: '活动', festivals: '节日', places: '地点' }

const current = ref(props.files?.[0] ?? '')
const dirty = ref(false)
const strict = ref<StrictValidationResult | null>(null)
const strictRunning = ref(false)
const strictError = ref<RequestFailure | null>(null)

const strictIssues = computed(() => (strict.value ? [...strict.value.errors, ...strict.value.warnings] : []))
const statistics = computed<StellaKeyValueItem[]>(() =>
  Object.entries(strict.value?.statistics ?? {}).map(([key, value]) => ({ label: STAT_LABELS[key] ?? key, value }))
)

function onDirty(value: boolean) {
  dirty.value = value
  emit('update:dirty', value)
}

function onSaved(outcome: SaveOutcome) {
  // 保存后之前的严格校验结论不再成立
  strict.value = null
  emit('saved', outcome)
}

async function select(file: string) {
  if (file === current.value) return
  if (dirty.value) {
    const leave = await feedback.confirm({
      title: '还有未保存的修改',
      message: '切换文件会丢掉这个文件里未保存的改动。',
      confirmText: '切换',
      danger: true
    })
    if (!leave) return
  }
  onDirty(false)
  strict.value = null
  current.value = file
}

async function runStrict() {
  strictRunning.value = true
  strictError.value = null
  try {
    strict.value = await roleStudioService.validateWorldStrict(props.roleId)
  } catch (failure) {
    strictError.value = requestFailure(failure)
  } finally {
    strictRunning.value = false
  }
}
</script>

<style scoped>
.studio-world {
  display: grid;
  grid-template-columns: 200px minmax(0, 1fr);
  gap: var(--spacing-lg);
  align-items: start;
}

.studio-world__files {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.studio-world__file {
  width: 100%;
  justify-content: flex-start;
}

.studio-world__file :deep(> span) {
  display: flex;
  flex: 1;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.studio-world__file-name {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.studio-world__editor {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-width: 0;
}
</style>
