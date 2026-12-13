<template>
  <div class="wizard-confirm">
    <div class="wizard-confirm__assets">
      <AssetSlot :role-id="draft.role_id" :role-name="draft.name" type="avatar" label="头像" required />
      <AssetSlot :role-id="draft.role_id" :role-name="draft.name" type="illustration" label="立绘" />
    </div>

    <StellaGlassCard title="确认" padding="md">
      <StellaKeyValue :items="summary" :columns="2" />
    </StellaGlassCard>

    <!-- 缺什么由后端 finalize 逐项给出（契约 N3），前端不自己判断完整性 -->
    <StudioIssueList v-if="issues.length" :issues="issues" :revealable="false" label="完成前还要补齐的项" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { StellaGlassCard, StellaKeyValue, type StellaKeyValueItem } from '@/components/ui'
import type { DocIssue, RoleDetail } from '@/api/roleStudio'
import type { ChapterDefinition, NotebookChapters } from '@/api/notebook'
import { requestFailure } from '@/api/response'
import { stickersService } from '@/api/stickers'
import { useRolesStore } from '@/stores/roles'
import AssetSlot from './AssetSlot.vue'
import StudioIssueList from './StudioIssueList.vue'

/** 向导最后一步（规划 §5.6，F-V4）：头像（必填）、立绘（可选），下面汇总基本信息和笔记各章是否写了 */
const props = defineProps<{ draft: RoleDetail; issues: DocIssue[]; notebook: NotebookChapters; definitions: ChapterDefinition[] }>()

const rolesStore = useRolesStore()

/** N11 §3.2：确认页的「表情包：N 张」读表情库的 counts；读不出来时不挡完成 */
const stickerTotal = ref<number | null | undefined>(undefined)
const stickerCode = ref<string | null>(null)
const stickerText = computed(() => {
  if (stickerTotal.value === undefined) return '读取中'
  if (stickerTotal.value === null) return `读不出来${stickerCode.value ? `（${stickerCode.value}）` : ''}，不影响完成`
  return stickerTotal.value ? `${stickerTotal.value} 张` : '没有（她只发文字，以后可以在角色工坊里加）'
})
onMounted(async () => {
  try {
    stickerTotal.value = (await stickersService.list(props.draft.role_id)).counts.total
  } catch (error) {
    // 只是汇总里的一行：写明读不出来（附错误码），不打断确认页
    stickerTotal.value = null
    stickerCode.value = requestFailure(error).code ?? null
  }
})

/** 头像以注册表为准：上传后注册表会刷新，草稿详情是进入这一步时的快照 */
const registry = computed(() => rolesStore.byId.get(props.draft.role_id) ?? props.draft)

const summary = computed<StellaKeyValueItem[]>(() => [
  { label: '显示名', value: registry.value.name },
  { label: '角色 ID', value: registry.value.role_id, mono: true },
  { label: '简介', value: registry.value.description },
  { label: '作者', value: registry.value.author },
  { label: '头像', value: registry.value.assets?.avatar ? '已上传' : '还没有（必填）' },
  { label: '立绘', value: registry.value.assets?.illustration ? '已上传' : '没有（可选）' },
  { label: '表情包', value: stickerText.value },
  ...props.definitions.map(definition => ({
    label: definition.title,
    value: props.notebook[definition.id]?.trim()
      ? `已写 ${props.notebook[definition.id].trim().length} 字`
      : definition.required ? '还没写（必填）' : '空着（之后再写）'
  }))
])
</script>

<style scoped>
.wizard-confirm {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.wizard-confirm__assets {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-lg);
}
</style>
