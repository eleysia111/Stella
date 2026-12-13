<template>
  <div class="role-studio">
    <StellaButton variant="text" :icon="ArrowLeft" class="role-studio__back" @click="router.push('/roles')">角色库</StellaButton>

    <StellaSkeleton v-if="loading && !detail" :rows="6" />
    <StellaInlineError v-else-if="error" :error="error" :retry="load" />
    <template v-else-if="detail && role">
      <StellaGlassCard padding="md">
      <header class="role-studio__head">
        <StellaAvatar :src="rolesStore.assetUrl(role.role_id, 'avatar')" :name="role.name" :size="64" />
        <div class="role-studio__title">
          <h2 class="role-studio__name">{{ role.name }}</h2>
          <p class="role-studio__meta">
            <span>v{{ role.version }}</span>
            <StellaBadge v-if="badge.status" :status="badge.status" :text="badge.text" />
            <StellaBadge v-else tone="neutral" :text="badge.text" />
          </p>
        </div>
        <StellaButton v-if="exportable" :icon="Download" @click="exportOpen = true">导出 .sor</StellaButton>
      </header>
      </StellaGlassCard>

      <!-- 只对运行中的角色出现：未启用的角色改完后下次启用直接生效（规划 §5.4） -->
      <StellaAlert
        v-if="role.status === 'active' && role.pending_restart"
        type="warning"
        title="有修改尚未生效"
        description="重新加载这个角色后生效。重启服务不会重新读取角色文件。"
      >
        <template #actions>
          <StellaButton size="sm" variant="primary" @click="rolesStore.requestSwitch(role.role_id)">重新加载角色</StellaButton>
        </template>
      </StellaAlert>

      <StellaAlert v-if="role.status === 'draft'" type="info" title="这是一个还没完成的草稿" description="完成新建向导后才能启用。">
        <template #actions>
          <RouteButton :to="`/roles/new?draft=${role.role_id}`" size="sm" unavailable-text="新建向导还没有开放">回到向导</RouteButton>
        </template>
      </StellaAlert>

      <StellaAlert
        v-if="role.status === 'retained'"
        type="warning"
        title="这个角色的角色包已经删除"
        description="没有可以编辑的文件。到角色库导入原来的包可以恢复。"
      />
      <StellaAlert v-else-if="!role.editable" type="info" title="这个角色不能编辑" description="应用自带的只读角色包不提供编辑。" />
      <template v-else>
        <RoleIssueList v-if="role.status === 'blocked'" :issues="role.validation_issues" label="角色包校验问题" />

        <!-- G40（D29 §5）：只有第 1 版说话方式的数据角色才有；升级后 voice_schema 变 2，这张卡消失 -->
        <VoiceUpgradePanel v-if="detail.voice_schema === 1 && role.status !== 'draft'" :role-id="role.role_id" @upgraded="refresh" />

        <StellaGlassCard padding="lg">
        <StellaTabs :key="role.role_id" v-model="tab" :tabs="TABS" lazy>
          <!-- F-V4：默认是笔记本，按章节写自然语言；保存只存笔记，应用到角色才转换 -->
          <template #notebook>
            <NotebookEditor
              ref="notebook"
              :role-id="role.role_id"
              :role-status="roleStatus"
              @open-advanced="openAdvanced"
              @open-assets="tab = 'assets'"
              @applied="refresh"
              @update:dirty="value => (dirty.notebook = value)"
            />
          </template>
          <template #basic>
            <StudioBasicInfo :role="detail" @saved="refresh" @update:dirty="value => (dirty.basic = value)" />
          </template>
          <template #assets>
            <div class="role-studio__assets">
              <AssetSlot :role-id="role.role_id" :role-name="role.name" type="avatar" label="头像" />
              <AssetSlot :role-id="role.role_id" :role-name="role.name" type="illustration" label="立绘" />
            </div>
          </template>
          <template #stickers>
            <StickerStudio :role-id="role.role_id" :role-name="role.name" />
          </template>
        </StellaTabs>
        </StellaGlassCard>

        <!-- 原来的人设、说话方式、世界文件编辑器收进「高级」，默认收起，只给需要精确控制的人用（审计 §5.1） -->
        <StellaGlassCard ref="advancedCard" padding="lg">
          <StellaCollapse v-model="advancedOpen" :items="ADVANCED_ITEMS">
            <template #advanced>
              <StellaAlert
                type="info"
                title="这里直接改角色运行文件"
                description="改完后笔记会显示「和角色文件对不上」，需要重新整理笔记才能再用笔记应用；不会自动覆盖你的笔记。"
              />
              <!-- 收起时不挂载：编辑器会读文件并加载 Monaco，没打开「高级」就不花这些 -->
              <StellaTabs v-if="advancedMounted" v-model="advancedTab" :tabs="ADVANCED_TABS" lazy class="role-studio__advanced-tabs">
                <template #persona>
                  <DocEditor
                    :role-id="role.role_id"
                    kind="persona"
                    language="plaintext"
                    label="人设"
                    :role-status="roleStatus"
                    :ai="{ target: 'persona', roleName: role.name, brief: role.description }"
                    @saved="advancedSaved"
                    @update:dirty="value => (dirty.persona = value)"
                  />
                </template>
                <template #style>
                  <DocEditor
                    :role-id="role.role_id"
                    kind="speaking-style"
                    language="yaml"
                    label="说话方式（persona/rules.yaml）"
                    :role-status="roleStatus"
                    :ai="{ target: 'speaking_style', roleName: role.name, brief: role.description }"
                    @saved="advancedSaved"
                    @update:dirty="value => (dirty.style = value)"
                  />
                </template>
                <template #world>
                  <StudioWorld
                    :role-id="role.role_id"
                    :files="detail.world_files"
                    :role-status="roleStatus"
                    @saved="advancedSaved"
                    @update:dirty="value => (dirty.world = value)"
                  />
                </template>
              </StellaTabs>
            </template>
          </StellaCollapse>
        </StellaGlassCard>
      </template>
    </template>
    <ExportRoleDialog v-if="exportOpen && role" v-model:visible="exportOpen" :role="role" />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import { ArrowLeft, Download } from '@element-plus/icons-vue'
import {
  StellaAlert,
  StellaAvatar,
  StellaBadge,
  StellaButton,
  StellaCollapse,
  StellaGlassCard,
  StellaInlineError,
  StellaSkeleton,
  StellaTabs,
  feedback,
  type StellaStatus
} from '@/components/ui'
import RouteButton from '@/components/console/RouteButton.vue'
import ExportRoleDialog from '@/components/roles/ExportRoleDialog.vue'
import RoleIssueList from '@/components/roles/RoleIssueList.vue'
import AssetSlot from '@/components/studio/AssetSlot.vue'
import DocEditor from '@/components/studio/DocEditor.vue'
import StudioBasicInfo from '@/components/studio/StudioBasicInfo.vue'
import StudioWorld from '@/components/studio/StudioWorld.vue'
import VoiceUpgradePanel from '@/components/studio/VoiceUpgradePanel.vue'
import NotebookEditor from '@/components/studio/notebook/NotebookEditor.vue'
import StickerStudio from '@/components/stickers/StickerStudio.vue'
import { requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type RoleDetail } from '@/api/roleStudio'
import { type RoleStatus } from '@/api/roles'
import { useRolesStore } from '@/stores/roles'
import { useSystemStore } from '@/stores/system'

/**
 * 角色工作室 `/roles/:roleId/studio`（规划 §5.4）。范围是注册表里 editable 的任何角色。
 * 状态、名称、待生效标记取注册表（实时）；世界文件清单取角色详情。
 */
const TABS = [
  { label: '笔记本', name: 'notebook' },
  { label: '基本信息', name: 'basic' },
  { label: '形象', name: 'assets' },
  // v1.1.3 G17（§2.2 第 1 条）：表情只属于这个角色，入口在工坊，侧栏不加
  { label: '表情包', name: 'stickers' }
]

const ADVANCED_ITEMS = [{ name: 'advanced', title: '高级', description: '直接编辑人设、说话方式和世界文件' }]
const ADVANCED_TABS = [
  { label: '人设', name: 'persona' },
  { label: '说话方式', name: 'style' },
  { label: '世界设定', name: 'world' }
]
/** 旧链接 ?tab=persona|style|world 直接展开「高级」对应的页 */
const LEGACY_TABS = ['persona', 'style', 'world']

const STATUS_BADGE: Record<RoleStatus, { text: string; status?: StellaStatus }> = {
  active: { text: '运行中', status: 'success' },
  inactive: { text: '未启用' },
  draft: { text: '草稿' },
  blocked: { text: '校验未通过', status: 'error' },
  retained: { text: '包已删除 · 数据保留', status: 'warning' }
}

const route = useRoute()
const router = useRouter()
const rolesStore = useRolesStore()
const systemStore = useSystemStore()

const roleId = computed(() => String(route.params.roleId ?? ''))
const detail = ref<RoleDetail | null>(null)
const loading = ref(false)
const error = ref<RequestFailure | null>(null)
/** D30 §5：导出先开对话框，有表情时可以选择带上表情包 */
const exportOpen = ref(false)
const queryTab = String(route.query.tab ?? '')
const tab = ref(TABS.some(item => item.name === queryTab) ? queryTab : 'notebook')
const advancedOpen = ref<string[]>(LEGACY_TABS.includes(queryTab) ? ['advanced'] : [])
const advancedTab = ref(LEGACY_TABS.includes(queryTab) ? queryTab : 'persona')
/** 打开过一次就保持挂载，收起再展开不丢未保存的修改 */
const advancedMounted = ref(advancedOpen.value.length > 0)
watch(advancedOpen, value => {
  if (value.length) advancedMounted.value = true
})
const advancedCard = ref<InstanceType<typeof StellaGlassCard> | null>(null)
const notebook = ref<InstanceType<typeof NotebookEditor> | null>(null)
const dirty = reactive({ notebook: false, basic: false, persona: false, style: false, world: false })

/** 注册表里的条目是实时的（保存、重新加载角色后会刷新）；详情只在进入时读一次 */
const role = computed(() => rolesStore.byId.get(roleId.value) ?? detail.value)
const badge = computed(() => STATUS_BADGE[role.value?.status ?? 'inactive'])
const roleStatus = computed<'active' | 'draft' | 'other'>(() =>
  role.value?.status === 'active' ? 'active' : role.value?.status === 'draft' ? 'draft' : 'other'
)
const exportable = computed(() => role.value && !['draft', 'retained'].includes(role.value.status))
const anyDirty = computed(() => Object.values(dirty).some(Boolean))

async function load() {
  loading.value = true
  error.value = null
  try {
    const [value] = await Promise.all([roleStudioService.getRole(roleId.value), rolesStore.load()])
    detail.value = value
  } catch (failure) {
    error.value = requestFailure(failure)
  } finally {
    loading.value = false
  }
}

/** 保存之后：注册表（待生效标记、名称）与系统状态（控制台的待处理）都要重读 */
async function refresh() {
  const [value] = await Promise.all([roleStudioService.getRole(roleId.value), rolesStore.load(), systemStore.fetchState()])
  detail.value = value
}

/** 笔记里遇到无法无损定位的原设定（SOURCE_SECTION_UNMAPPABLE）或 out_of_sync 时，引导到高级编辑 */
function openAdvanced() {
  advancedOpen.value = ['advanced']
  advancedTab.value = 'persona'
  void nextTick(() => (advancedCard.value?.$el as HTMLElement | undefined)?.scrollIntoView({ behavior: 'smooth', block: 'start' }))
}

/** 高级编辑改了运行文件：注册表刷新，笔记重读以得到新的 out_of_sync */
async function advancedSaved() {
  await refresh()
  await notebook.value?.reload()
}

watch(roleId, () => {
  detail.value = null
  Object.assign(dirty, { notebook: false, basic: false, persona: false, style: false, world: false })
  load()
})

/** 离开页面时如有未保存改动，拦下确认（规划 §5.4 第 5 步） */
onBeforeRouteLeave(async () => {
  if (!anyDirty.value) return true
  return feedback.confirm({
    title: '还有未保存的修改',
    message: '离开这个页面会丢掉未保存的改动。',
    confirmText: '离开',
    danger: true
  })
})

function beforeUnload(event: BeforeUnloadEvent) {
  if (anyDirty.value) event.preventDefault()
}

onMounted(() => {
  load()
  window.addEventListener('beforeunload', beforeUnload)
})

onBeforeUnmount(() => window.removeEventListener('beforeunload', beforeUnload))
</script>

<style scoped>
.role-studio {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.role-studio__back {
  align-self: flex-start;
}

.role-studio__head {
  display: flex;
  align-items: center;
  gap: var(--spacing-lg);
}

.role-studio__title {
  flex: 1;
  min-width: 0;
}

.role-studio__name {
  margin: 0;
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.role-studio__meta {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.role-studio__advanced-tabs {
  margin-top: var(--spacing-lg);
}

.role-studio__assets {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-lg);
}
</style>
