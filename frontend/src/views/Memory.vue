<template>
  <div class="memory">
    <!-- 角色未确定：不加载、不提交 -->
    <div v-if="!roleContextStore.hasContext" class="scope-gate">
      <img
        src="@/assets/images/empty_states/empty_state_memory.png"
        alt="未选择角色"
        class="gate-icon"
      />
      <h3>还没有选择要查看的角色</h3>
      <p>记忆属于某个角色。请在顶栏「当前伴侣」里选一个角色，或等待桌面宿主绑定运行中的伴侣。</p>
    </div>

    <template v-else>
      <div class="page-head">
        <!-- 视图切换是 3 个互斥选项：用 Segmented（积木规范 §4.2），各视图仍按 v-if 挂载 / 卸载 -->
        <StellaSegmented
          :model-value="activeView"
          :options="VIEW_OPTIONS"
          ariaLabel="记忆视图"
          @update:model-value="onViewChange"
        />
        <!-- G34（K44）：还有记忆在整理成微故事时显示进度，整理完就不显示 -->
        <NarrativeBackfillNotice />
      </div>

      <!-- ================= 记忆星图（3D） ================= -->
      <template v-if="activeView === 'constellation'">
        <div class="constellation-host">
          <ConstellationGraph @drilldown="handleConstellationDrilldown" />
        </div>
        <EpisodeDrawer />
      </template>

      <!-- ================= 时间轴 ================= -->
      <template v-else-if="activeView === 'timeline'">
        <div class="filters-row timeline-filters">
          <div class="field">
            <span class="filter-label">开始日期</span>
            <StellaDatePicker v-model="filterFrom" placeholder="开始日期" aria-label="开始日期" class="date-input" />
          </div>
          <div class="field">
            <span class="filter-label">结束日期</span>
            <StellaDatePicker v-model="filterTo" placeholder="结束日期" aria-label="结束日期" class="date-input" />
          </div>
          <div class="field">
            <span class="filter-label">联系人</span>
            <!-- G31：从联系人名录里选；G32 有名字之后显示名字（现在名录没有名字的退回原值） -->
            <StellaSelect
              :model-value="filterEntity || undefined"
              :options="contactFilterOptions"
              filterable
              clearable
              :loading="directory.loading"
              placeholder="全部联系人"
              empty-text="还没有联系人"
              aria-label="联系人"
              class="entity-input"
              @update:model-value="onContactFilterChange"
            />
          </div>
          <div class="field">
            <span class="filter-label">重要度</span>
            <span class="range">
              <StellaInputNumber
                v-model="filterImportanceMin"
                :min="0"
                :max="1"
                :step="0.1"
                :precision="1"
                placeholder="0"
                aria-label="重要度下限"
                class="narrow"
              />
              <span class="range-sep">–</span>
              <StellaInputNumber
                v-model="filterImportanceMax"
                :min="0"
                :max="1"
                :step="0.1"
                :precision="1"
                placeholder="1"
                aria-label="重要度上限"
                class="narrow"
              />
            </span>
          </div>
          <div class="field checkbox-field">
            <StellaCheckbox v-model="filterDormant" label="显示已休眠" />
          </div>
          <StellaButton variant="primary" :loading="viewStore.loading" @click="applyTimelineFilters">
            应用筛选
          </StellaButton>
        </div>

        <p v-if="dateError" class="inline-error" role="alert">{{ dateError }}</p>

        <p class="timeline-summary">
          已加载 {{ viewStore.episodes.length }} 条情景
          <span v-if="viewStore.totalEstimate">（约 {{ viewStore.totalEstimate }} 条）</span>
        </p>

        <MemoryTimeline
          :episodes="viewStore.episodes"
          :loading="viewStore.loading"
          :error="viewStore.error"
          :has-more="viewStore.hasMore"
          :started="viewStore.started"
          @select="handleSelectEpisode"
          @load-more="viewStore.loadMore()"
          @retry="viewStore.loadMore()"
        />

        <EpisodeDrawer />
      </template>

      <!-- ================= 全层管理 ================= -->
      <template v-else>
        <div class="toolbar">
          <!-- 与原先一致：只在回车或清空时搜索，输入过程中不发请求 -->
          <StellaSearchInput
            v-model="memoryStore.searchQuery"
            placeholder="搜索记忆..."
            aria-label="搜索记忆"
            class="search-input"
            @search="handleSearch"
          />

          <StellaButton variant="primary" :icon="Plus" @click="showAddDialog = true">新增记忆</StellaButton>
        </div>

        <div class="filters-row">
          <div class="filter-controls">
            <span class="filter-label">保留策略：</span>
            <StellaSelect
              :model-value="memoryStore.retention ?? RETENTION_ALL"
              :options="RETENTION_OPTIONS"
              size="sm"
              class="filter-select"
              aria-label="保留策略"
              @update:model-value="onRetentionChange"
            />

            <span class="filter-label">排序：</span>
            <StellaSelect
              :model-value="manageSort"
              :options="SORT_OPTIONS"
              size="sm"
              class="filter-select"
              aria-label="排序"
              @update:model-value="onSortChange"
            />

            <StellaCheckbox
              :model-value="memoryStore.includeDormant"
              label="显示已休眠"
              @update:model-value="onIncludeDormantChange"
            />

            <!-- G31：默认只列整理过的层（情景、语义、信念等），一条条原始消息要勾选才显示 -->
            <StellaCheckbox
              :model-value="memoryStore.showEventLayer"
              label="显示事件层（原始消息）"
              @update:model-value="onShowEventLayerChange"
            />
          </div>
        </div>

        <StellaAlert
          v-if="memoryStore.error"
          :key="memoryStore.error"
          type="error"
          :title="memoryStore.error"
          closable
          @close="memoryStore.clearError"
        />

        <!--
          标签默认收起：这里是「当前页」的标签，数量随分页漂移，
          平铺会把首屏挤满且价值不高。收起时仍显示已选中的，不丢筛选状态。
        -->
        <div v-if="memoryStore.allTags.length > 0" class="tags-filter">
          <StellaButton
            variant="text"
            size="sm"
            :icon="tagsExpanded ? ArrowUp : ArrowDown"
            :aria-expanded="tagsExpanded ? 'true' : 'false'"
            @click="tagsExpanded = !tagsExpanded"
          >
            当前页标签（{{ memoryStore.allTags.length }}）
          </StellaButton>

          <div v-if="tagsExpanded || memoryStore.selectedTags.length" class="tags-body">
            <!-- 选中是「填充型选中」：紫色实心；再点一次取消，与原先 closable 标签等价 -->
            <StellaButton
              v-for="tag in (tagsExpanded ? memoryStore.allTags : memoryStore.selectedTags)"
              :key="tag"
              size="sm"
              :variant="memoryStore.selectedTags.includes(tag) ? 'primary' : 'secondary'"
              :icon="memoryStore.selectedTags.includes(tag) ? Close : undefined"
              :aria-pressed="memoryStore.selectedTags.includes(tag) ? 'true' : 'false'"
              @click="toggleTag(tag)"
            >
              {{ tag }}
            </StellaButton>
          </div>
        </div>

        <div v-if="memoryStore.isLoading" class="state-note"><StellaSpinner /> 正在加载记忆...</div>

        <StellaEmpty v-else-if="memoryStore.memories.length === 0" illustration="memory" title="暂无记忆记录" />

        <div v-else class="memory-list">
          <StellaGlassCard
            v-for="memory in memoryStore.memories"
            :key="memory.id"
            hoverable
            padding="lg"
            class="memory-card"
            :class="{ 'has-narrative': cardText(memory).isNarrative }"
          >
            <div class="memory-header">
              <div class="memory-info">
                <div class="memory-title-row">
                  <!-- G31：后端没有标题时用正文开头充当标题，和正文一样就只显示一次 -->
                  <h4 v-if="cardText(memory).heading" class="memory-title">{{ cardText(memory).heading }}</h4>
                  <div class="memory-badges">
                    <StellaBadge :text="sourceTypeLabel(memory)" />
                    <StellaBadge v-if="memory.layer" v-bind="layerBadge(memory.layer)" :text="layerLabel(memory.layer)" />
                    <StellaBadge v-if="cardText(memory).isNarrative" text="微故事" />
                    <StellaBadge v-if="memory.dormant" text="已休眠" />
                    <!-- D24：在哪说的（私聊 / 群「名」）；整理合成的可能有几处 -->
                    <StellaBadge v-for="origin in memoryOriginLabels(memory.origins)" :key="origin" :text="origin" />
                  </div>
                </div>
                <p class="memory-excerpt" :class="{ narrative: cardText(memory).isNarrative }">{{ excerpt(cardText(memory).body) }}</p>
                <template v-if="cardText(memory).rawExcerpt">
                  <StellaButton
                    variant="text"
                    size="sm"
                    class="raw-toggle"
                    :aria-expanded="rawExpanded[memory.id] ? 'true' : 'false'"
                    @click="toggleRaw(memory.id)"
                  >
                    {{ rawExpanded[memory.id] ? '收起原始摘录' : '查看原始摘录' }}
                  </StellaButton>
                  <p v-show="rawExpanded[memory.id]" class="raw-excerpt">{{ cardText(memory).rawExcerpt }}</p>
                </template>

                <div class="memory-meta">
                  <span v-if="memory.importance !== undefined" class="meta-item" :title="`重要度: ${memory.importance.toFixed(2)}`">
                    <span class="importance-bar">
                      <span class="importance-fill" :style="{ width: `${memory.importance * 100}%` }"></span>
                    </span>
                    <span class="meta-value">{{ Math.round(memory.importance * 100) }}%</span>
                  </span>
                  <span v-if="memory.confidence !== undefined" class="meta-item" :title="`置信度: ${memory.confidence.toFixed(2)}`">
                    <span class="meta-value">置信度 {{ Math.round(memory.confidence * 100) }}%</span>
                  </span>
                  <span v-if="memory.retention" class="meta-item">
                    <span class="meta-value">保留 {{ retentionLabel(memory.retention) }}</span>
                  </span>
                  <span v-if="memory.event_occurred_at" class="meta-item" :title="formatDate(memory.event_occurred_at)">
                    <span class="meta-value">{{ formatRelativeDate(memory.event_occurred_at) }}</span>
                  </span>
                </div>

                <div v-if="memory.tags && memory.tags.length > 0" class="memory-tags">
                  <StellaBadge v-for="tag in memory.tags" :key="tag" :text="tag" />
                </div>
                <span class="memory-time">更新于 {{ formatDate(memory.updatedAt) }}</span>
              </div>
              <div class="memory-actions">
                <StellaButton variant="ghost" size="sm" @click="handleViewDetail(memory.id)">查看</StellaButton>
                <StellaButton variant="ghost" size="sm" @click="handleEditMemory(memory)">编辑</StellaButton>
                <StellaButton variant="danger" size="sm" @click="handleDeleteMemory(memory.id)">删除</StellaButton>
              </div>
            </div>
          </StellaGlassCard>
        </div>

        <div v-if="totalPages > 1" class="pagination">
          <StellaPagination
            :page="memoryStore.currentPage"
            :page-size="memoryStore.pageSize"
            :page-sizes="[memoryStore.pageSize]"
            :total="memoryStore.totalCount"
            :disabled="memoryStore.isLoading"
            @update:page="goToPage"
          />
        </div>
      </template>
    </template>

    <!-- 添加/编辑记忆对话框 -->
    <StellaModal
      v-model:visible="showAddDialog"
      :title="editingMemory ? '编辑记忆' : '新增记忆'"
      width="600px"
    >
      <form class="memory-form" @submit.prevent>
        <div class="form-group">
          <label>标题 *</label>
          <StellaInput v-model="memoryForm.title" placeholder="记忆标题" aria-label="标题" />
        </div>

        <div class="form-group">
          <label>内容 *</label>
          <StellaTextarea v-model="memoryForm.content" placeholder="记忆内容" :rows="6" aria-label="内容" />
        </div>

        <div class="form-group">
          <label>标签</label>
          <StellaSelect
            :model-value="memoryForm.tags"
            :options="formTagOptions"
            multiple
            allow-create
            placeholder="选择或输入标签"
            aria-label="标签"
            @update:model-value="onFormTagsChange"
          />
        </div>
      </form>

      <template #footer>
        <StellaButton @click="showAddDialog = false">取消</StellaButton>
        <StellaButton variant="primary" :loading="memoryStore.isSaving" @click="handleSaveMemory">
          保存
        </StellaButton>
      </template>
    </StellaModal>

    <!-- 详情对话框 -->
    <StellaModal v-model:visible="showDetailDialog" :title="detailTitle" width="800px">
      <div v-if="memoryStore.detailLoading" class="state-note"><StellaSpinner /> 正在加载详情...</div>
      <div v-else-if="memoryStore.detailError" class="state-note state-error" role="alert">
        {{ memoryStore.detailError }}
      </div>
      <div v-else-if="memoryStore.currentMemory" class="memory-detail">
        <div class="detail-header">
          <div class="detail-badges">
            <StellaBadge size="md" :text="sourceTypeLabel(memoryStore.currentMemory)" />
            <StellaBadge
              v-if="memoryStore.currentMemory.layer"
              size="md"
              v-bind="layerBadge(memoryStore.currentMemory.layer)"
              :text="layerLabel(memoryStore.currentMemory.layer)"
            />
            <StellaBadge
              v-for="origin in memoryOriginLabels(memoryStore.currentMemory.origins)"
              :key="origin"
              size="md"
              :text="origin"
            />
          </div>
        </div>

        <div class="detail-content">{{ cardText(memoryStore.currentMemory).body }}</div>
        <div v-if="cardText(memoryStore.currentMemory).rawExcerpt" class="detail-raw">
          <span class="label">原始摘录</span>
          <p>{{ cardText(memoryStore.currentMemory).rawExcerpt }}</p>
        </div>

        <div class="detail-sections">
          <div class="detail-section">
            <h4 class="section-title">记忆状态</h4>
            <div class="provenance-grid">
              <div v-if="memoryStore.currentMemory.importance !== undefined" class="provenance-item">
                <span class="label">重要度</span>
                <span class="value">{{ Math.round(memoryStore.currentMemory.importance * 100) }}%</span>
              </div>
              <div v-if="memoryStore.currentMemory.confidence !== undefined" class="provenance-item">
                <span class="label">置信度</span>
                <span class="value">{{ Math.round(memoryStore.currentMemory.confidence * 100) }}%</span>
              </div>
              <div v-if="memoryStore.currentMemory.retention" class="provenance-item">
                <span class="label">保留策略</span>
                <span class="value">{{ retentionLabel(memoryStore.currentMemory.retention) }}</span>
              </div>
              <div class="provenance-item">
                <span class="label">保留分</span>
                <span class="value">
                  {{ memoryStore.currentMemory.retention_score === null || memoryStore.currentMemory.retention_score === undefined
                    ? '尚未评估'
                    : `${Math.round(memoryStore.currentMemory.retention_score * 100)}%` }}
                </span>
              </div>
              <div class="provenance-item">
                <span class="label">休眠状态</span>
                <span class="value">{{ memoryStore.currentMemory.dormant ? '已休眠' : '活跃' }}</span>
              </div>
              <div v-if="memoryStore.currentMemory.event_occurred_at" class="provenance-item">
                <span class="label">事件时间</span>
                <span class="value">{{ formatDate(memoryStore.currentMemory.event_occurred_at) }}</span>
              </div>
              <div class="provenance-item">
                <span class="label">来源</span>
                <span class="value">{{ sourceTypeLabel(memoryStore.currentMemory) }}</span>
              </div>
              <div v-if="memoryStore.currentMemory.lifecycle" class="provenance-item">
                <span class="label">状态</span>
                <span class="value">{{ lifecycleLabel(memoryStore.currentMemory.lifecycle) }}</span>
              </div>
            </div>
          </div>
        </div>

        <!-- G31：机器 ID 和原始枚举只在这里，默认收起 -->
        <StellaCollapse v-model="techOpen" :items="[{ name: 'tech', title: '技术信息', description: '排查问题时用' }]">
          <template #tech>
            <dl class="tech-grid">
              <template v-for="row in memoryTechnicalRows(memoryStore.currentMemory)" :key="row.label">
                <dt>{{ row.label }}</dt>
                <dd class="mono">{{ row.value }}</dd>
              </template>
            </dl>
          </template>
        </StellaCollapse>

        <div
          v-if="memoryStore.currentMemory.tags && memoryStore.currentMemory.tags.length > 0"
          class="detail-tags"
        >
          <StellaBadge v-for="tag in memoryStore.currentMemory.tags" :key="tag" size="md" :text="tag" />
        </div>
        <div class="detail-meta">
          <p>创建时间：{{ formatDate(memoryStore.currentMemory.createdAt) }}</p>
          <p>修改时间：{{ formatDate(memoryStore.currentMemory.updatedAt) }}</p>
        </div>
      </div>

      <template #footer>
        <StellaButton @click="showDetailDialog = false">关闭</StellaButton>
        <StellaButton variant="primary" :disabled="!memoryStore.currentMemory" @click="handleEditFromDetail">编辑</StellaButton>
      </template>
    </StellaModal>
  </div>
</template>

<script setup lang="ts">
import { formatProjectDateTime, PROJECT_UTC_OFFSET } from '@/utils/time'
import { computed, onMounted, ref, watch } from 'vue'
import { useLiveRefresh } from '@/composables/useLiveRefresh'
import { useMemoryStore } from '@/stores/memory'
import { useMemoryViewStore } from '@/stores/memoryView'
import { useRoleContextStore } from '@/stores/roleContext'
import {
  layerLabel,
  lifecycleLabel,
  memoryCardText,
  memoryOriginLabels,
  memoryTechnicalRows,
  sourceTypeLabel
} from '@/utils/memoryPresentation'
import { useContactDirectoryStore } from '@/stores/contactDirectory'
import { Memory, Episode } from '@/api/memory'
import MemoryTimeline from '@/components/memory/MemoryTimeline.vue'
import NarrativeBackfillNotice from '@/components/memory/NarrativeBackfillNotice.vue'
import EpisodeDrawer from '@/components/memory/EpisodeDrawer.vue'
import ConstellationGraph from '@/components/memory/ConstellationGraph.vue'
import type { ConstellationNode } from '@/api/constellation'
import { ArrowDown, ArrowUp, Close, Plus } from '@element-plus/icons-vue'
import {
  feedback,
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCheckbox,
  StellaCollapse,
  StellaDatePicker,
  StellaEmpty,
  StellaGlassCard,
  StellaInput,
  StellaInputNumber,
  StellaModal,
  StellaPagination,
  StellaSearchInput,
  StellaSegmented,
  StellaSelect,
  StellaSpinner,
  StellaTextarea,
  type StellaLayer,
  type StellaOption,
  type StellaOptionValue
} from '@/components/ui'

const memoryStore = useMemoryStore()
const viewStore = useMemoryViewStore()
const roleContextStore = useRoleContextStore()

type ViewKey = 'timeline' | 'constellation' | 'manage'
const views: { key: ViewKey; label: string }[] = [
  { key: 'timeline', label: '时间轴' },
  { key: 'constellation', label: '记忆星图' },
  { key: 'manage', label: '全层管理' }
]
const activeView = ref<ViewKey>('timeline')
const VIEW_OPTIONS: StellaOption[] = views.map(item => ({ label: item.label, value: item.key }))

function onViewChange(value: StellaOptionValue) {
  void switchView(value as ViewKey)
}

/** 「全部」用哨兵值占位：选项值不能是 undefined，空串又会被 ElSelect 当成未选择；回写时还原为 undefined */
const RETENTION_ALL = 'all'
const RETENTION_OPTIONS: StellaOption[] = [
  { label: '全部', value: RETENTION_ALL },
  { label: '短期', value: 'short' },
  { label: '中期', value: 'mid' },
  { label: '长期', value: 'long' }
]

const SORT_OPTIONS: StellaOption[] = [
  { label: '最近更新', value: 'updatedAt-desc' },
  { label: '创建时间', value: 'createdAt-desc' },
  { label: '标题 A-Z', value: 'title-asc' }
]

type SelectValue = StellaOptionValue | StellaOptionValue[] | null | undefined

function onRetentionChange(value: SelectValue) {
  memoryStore.retention = (typeof value === 'string' && value !== RETENTION_ALL ? value : undefined) as typeof memoryStore.retention
  void reloadManage()
}

function onSortChange(value: SelectValue) {
  if (typeof value !== 'string' || value === manageSort.value) return
  manageSort.value = value
  handleSort()
}

function onIncludeDormantChange(value: boolean | StellaOptionValue[]) {
  memoryStore.includeDormant = value === true
  void reloadManage()
}

function onShowEventLayerChange(value: boolean | StellaOptionValue[]) {
  memoryStore.showEventLayer = value === true
  void reloadManage()
}

// 时间轴「联系人」筛选：选项来自联系人名录（与时间轴条目上的名字同一份）
const directory = useContactDirectoryStore()
const contactFilterOptions = computed<StellaOption[]>(() =>
  directory.ids.map(id => ({ label: directory.displayName(id), value: id }))
)

function onContactFilterChange(value: SelectValue) {
  filterEntity.value = typeof value === 'string' ? value : ''
}

const LAYERS: readonly string[] = ['episodic', 'semantic', 'core_profile', 'event', 'belief', 'procedural']

/** 记忆层级色只经 StellaBadge layer= 输出（DESIGN.md）；契约外的层（如 session）用中性色 */
function layerBadge(layer: string): { layer: StellaLayer } | { tone: 'neutral' } {
  return LAYERS.includes(layer) ? { layer: layer as StellaLayer } : { tone: 'neutral' }
}

const formTagOptions = computed<StellaOption[]>(() =>
  Array.from(new Set([...memoryStore.allTags, ...memoryForm.value.tags])).map(tag => ({ label: tag, value: tag }))
)

function onFormTagsChange(value: SelectValue) {
  memoryForm.value.tags = Array.isArray(value) ? value.map(String) : []
}

function handleConstellationDrilldown(node: ConstellationNode) {
  if (node.drilldown === 'evidence') {
    viewStore.openEpisodeById(node)
  } else if (node.drilldown === 'trace') {
    void viewStore.openTrace(node.id)
  }
  // drilldown === 'none'：星图内部已高亮关联边，不打开抽屉
}

// 日期选择器清空时回写 null，toIsoDate 对空值统一返回 undefined
const filterFrom = ref<string | null>('')
const filterTo = ref<string | null>('')
const filterEntity = ref('')
const filterImportanceMin = ref<number | null>(null)
const filterImportanceMax = ref<number | null>(null)
const filterDormant = ref(false)
const dateError = ref('')

const showAddDialog = ref(false)
const showDetailDialog = ref(false)
const editingMemory = ref<Memory | null>(null)
const manageSort = ref('updatedAt-desc')
const tagsExpanded = ref(false)

const memoryForm = ref({
  title: '',
  content: '',
  tags: [] as string[]
})

/** 卡片上「查看原始摘录」的展开状态，按记忆 id 记 */
const rawExpanded = ref<Record<string, boolean>>({})
const techOpen = ref<string[]>([])

const cardText = (memory: Memory) => memoryCardText(memory)
// 详情标题：后端没给独立标题时（正文开头充当标题）不重复正文
const detailTitle = computed(() =>
  memoryStore.currentMemory ? cardText(memoryStore.currentMemory).heading ?? '记忆详情' : '记忆详情'
)

function toggleRaw(memoryId: string) {
  rawExpanded.value[memoryId] = !rawExpanded.value[memoryId]
}

const totalPages = computed(() =>
  Math.max(1, Math.ceil(memoryStore.totalCount / memoryStore.pageSize))
)

/**
 * 选择器给的是 YYYY-MM-DD，按项目时区 Asia/Shanghai 的当天起止换算；
 * 不带偏移的字符串会按开发机本地时区解释（AGENTS.md 时区规则）。输出仍是 UTC ISO，接口形状不变。
 */
function toIsoDate(value: string | null, endOfDay = false): string | undefined {
  if (!value) return undefined
  const parsed = new Date(`${value}T${endOfDay ? '23:59:59.999' : '00:00:00.000'}${PROJECT_UTC_OFFSET}`)
  return Number.isNaN(parsed.getTime()) ? undefined : parsed.toISOString()
}

async function applyTimelineFilters() {
  dateError.value = ''
  const after = toIsoDate(filterFrom.value)
  const before = toIsoDate(filterTo.value, true)
  if (after && before && after > before) {
    dateError.value = '开始日期不能晚于结束日期。'
    return
  }
  const min = filterImportanceMin.value === null ? undefined : Number(filterImportanceMin.value)
  const max = filterImportanceMax.value === null ? undefined : Number(filterImportanceMax.value)
  if ((min !== undefined && (Number.isNaN(min) || min < 0 || min > 1)) ||
      (max !== undefined && (Number.isNaN(max) || max < 0 || max > 1))) {
    dateError.value = '重要度必须在 0 到 1 之间。'
    return
  }
  if (min !== undefined && max !== undefined && min > max) {
    dateError.value = '重要度下限不能大于上限。'
    return
  }
  await viewStore.applyFilters({
    occurred_after: after,
    occurred_before: before,
    entity_id: filterEntity.value.trim() || undefined,
    importance_min: min,
    importance_max: max,
    include_dormant: filterDormant.value
  })
}

function handleSelectEpisode(episode: Episode) {
  viewStore.selectEpisode(episode)
}

async function switchView(key: ViewKey) {
  activeView.value = key
  if (key === 'manage' && memoryStore.memories.length === 0 && !memoryStore.isLoading) {
    await memoryStore.fetchMemories()
  }
}

async function reloadManage() {
  memoryStore.currentPage = 1
  await memoryStore.fetchMemories()
}

function goToPage(page: number) {
  memoryStore.currentPage = page
  void memoryStore.fetchMemories()
}

async function handleSearch() {
  memoryStore.currentPage = 1
  await memoryStore.fetchMemories()
}

function handleSort() {
  const [sortBy, sortOrder] = manageSort.value.split('-') as ['updatedAt' | 'createdAt' | 'title', 'asc' | 'desc']
  memoryStore.sortBy = sortBy
  memoryStore.sortOrder = sortOrder
  void reloadManage()
}

function toggleTag(tag: string) {
  const index = memoryStore.selectedTags.indexOf(tag)
  if (index > -1) {
    memoryStore.selectedTags.splice(index, 1)
  } else {
    memoryStore.selectedTags.push(tag)
  }
  void reloadManage()
}

const excerpt = (content: string) => {
  if (!content) return ''
  return content.length > 100 ? `${content.slice(0, 100)}...` : content
}

const formatDate = (dateStr: string | undefined) => {
  if (!dateStr) return '—'
  const date = new Date(dateStr)
  if (Number.isNaN(date.getTime())) return dateStr
  return formatProjectDateTime(date, { hour12: false })
}

const formatRelativeDate = (dateStr: string | undefined) => {
  if (!dateStr) return ''
  const now = new Date()
  const past = new Date(dateStr)
  const days = Math.floor((now.getTime() - past.getTime()) / (1000 * 60 * 60 * 24))
  if (days === 0) return '今天'
  if (days === 1) return '昨天'
  if (days < 7) return `${days} 天前`
  if (days < 30) return `${Math.floor(days / 7)} 周前`
  return formatDate(dateStr)
}

const retentionLabel = (value: string) =>
  ({ short: '短期', mid: '中期', long: '长期' } as Record<string, string>)[value] ?? value

async function handleViewDetail(id: string) {
  techOpen.value = []
  showDetailDialog.value = true
  await memoryStore.fetchMemoryDetail(id)
}

function handleEditMemory(memory: Memory) {
  editingMemory.value = memory
  memoryForm.value = {
    title: memory.title,
    content: memory.content,
    tags: memory.tags || []
  }
  showAddDialog.value = true
}

function handleEditFromDetail() {
  if (memoryStore.currentMemory) {
    handleEditMemory(memoryStore.currentMemory)
    showDetailDialog.value = false
  }
}

async function handleSaveMemory() {
  if (!memoryForm.value.title.trim() || !memoryForm.value.content.trim()) {
    feedback.warning('请填写标题和内容')
    return
  }

  const payload = {
    title: memoryForm.value.title.trim(),
    content: memoryForm.value.content.trim(),
    tags: memoryForm.value.tags
  }

  try {
    if (editingMemory.value) {
      await memoryStore.updateMemory(editingMemory.value.id, payload)
      feedback.success('记忆已更新')
    } else {
      await memoryStore.addMemory(payload)
      feedback.success('记忆已创建')
    }
    showAddDialog.value = false
    resetForm()
  } catch {
    feedback.error(memoryStore.error || '保存记忆失败')
  }
}

async function handleDeleteMemory(id: string) {
  const confirmed = await feedback.confirm({ title: '删除记忆', message: '确定要删除这条记忆吗？', danger: true })
  if (!confirmed) return
  try {
    await memoryStore.deleteMemory(id)
    feedback.success('记忆已删除')
  } catch {
    feedback.error(memoryStore.error || '删除记忆失败')
  }
}

function resetForm() {
  editingMemory.value = null
  memoryForm.value = {
    title: '',
    content: '',
    tags: []
  }
}

// 原先挂在 ElDialog @close 上：关闭（含保存后关闭、点关闭键）即重置表单
watch(showAddDialog, visible => {
  if (!visible) resetForm()
})

// 换了查看的角色就重读（store 在换角色时已同步清空）
watch(
  () => roleContextStore.context?.role_id,

  async (next) => {
    if (next) {
      await memoryStore.fetchMemories()
      await viewStore.loadMore()
    }
  }
)

/**
 * 事件流（N8 §6）：写入新记忆时重读列表。正在看某段经历时跳过这次，不打断阅读
 */
useLiveRefresh({
  memory: () => {
    if (!roleContextStore.hasContext) return
    if (activeView.value === 'manage') void memoryStore.fetchMemories()
    else if (activeView.value === 'timeline' && !viewStore.selected) void viewStore.applyFilters(viewStore.filters)
  }
})

onMounted(async () => {
  if (!roleContextStore.hasContext) return
  await viewStore.loadMore()
  if (activeView.value === 'manage') {
    await memoryStore.fetchMemories()
  }
})
</script>

<style scoped>
.memory {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.constellation-host {
  height: calc(100vh - 210px);
  min-height: 560px;
}

.scope-gate {
  text-align: center;
  padding: var(--spacing-3xl) var(--spacing-xl);
  color: var(--color-text-secondary);
  line-height: var(--line-height-relaxed);
}

.gate-icon {
  width: 120px;
  height: 120px;
  opacity: 0.5;
  margin-bottom: var(--spacing-lg);
}

.scope-gate h3 {
  margin: 0 0 var(--spacing-md);
  color: var(--color-text-primary);
}

.scope-gate p {
  max-width: 520px;
  margin: 0 auto;
  font-size: var(--font-size-body);
}

.scope-gate code {
  font-family: var(--font-family-mono);
  color: var(--color-primary-cyan);
}

.page-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-lg);
  flex-wrap: wrap;
}


.toolbar {
  display: flex;
  gap: var(--spacing-md);
  align-items: center;
}

.search-input {
  flex: 1;
  max-width: 400px;
}

/*
 * 筛选区的标签原来直接压在星空背景上，落在亮区时看不清（F12 验收遗留）。
 * 按积木规范，表单区不用毛玻璃，用实色表面。
 */
.filters-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  flex-wrap: wrap;
  gap: var(--spacing-md);
  padding: var(--spacing-md) var(--spacing-lg);
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
}

.timeline-filters {
  justify-content: flex-start;
  align-items: flex-end;
}

.field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.filter-label {
  color: var(--color-text-secondary);
  font-weight: var(--font-weight-medium);
  font-size: var(--font-size-small);
}

.date-input {
  width: 160px;
}

.entity-input {
  width: 220px;
}

.narrow {
  width: 96px;
}

/* ElInputNumber 自带 150px 宽，不收窄会把右侧的「显示已休眠」压住 */
.narrow :deep(.el-input-number) {
  width: 100%;
}

.range {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.range-sep {
  color: var(--color-text-tertiary);
}

.checkbox-field {
  justify-content: flex-end;
}

.filter-controls {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.filter-select {
  width: 140px;
}

.inline-error {
  margin: 0;
  color: var(--color-error);
  font-size: var(--font-size-small);
}

/* 同上：小字落在背景亮区时看不清，垫一层实色表面 */
.timeline-summary {
  width: fit-content;
  margin: 0;
  padding: var(--spacing-xs) var(--spacing-md);
  color: var(--color-text-secondary);
  font-size: var(--font-size-small);
  background: var(--color-bg-secondary);
  border-radius: var(--radius-md);
}

.state-note {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-2xl);
  text-align: center;
  color: var(--color-text-secondary);
}

.state-error {
  color: var(--color-error);
}

.tags-filter {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  flex-wrap: wrap;
  padding: var(--spacing-md);
  background-color: var(--color-bg-secondary);
  border-radius: var(--radius-md);
}

.tags-body {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
}

/* ElButton 相邻兄弟自带 margin-left，换行排布时统一用 gap */
.tags-body :deep(.el-button + .el-button),
.memory-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.memory-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.memory-card.has-narrative {
  border-left: 2px solid var(--color-primary-cyan);
}

.memory-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--spacing-lg);
}

.memory-info {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.memory-title-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.memory-title {
  margin: 0;
  font-size: var(--font-size-title);
  color: var(--color-text-primary);
  font-weight: var(--font-weight-semibold);
}

.memory-badges {
  display: flex;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.memory-excerpt {
  margin: 0;
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}

/* 微故事是主文案，用主文字色；原始摘录退成小字 */
.memory-excerpt.narrative {
  color: var(--color-text-primary);
  line-height: var(--line-height-relaxed);
}

.raw-toggle {
  align-self: flex-start;
}

.raw-excerpt {
  margin: 0;
  padding-left: var(--spacing-md);
  border-left: 1px solid var(--color-border-light);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.memory-meta {
  display: flex;
  gap: var(--spacing-lg);
  flex-wrap: wrap;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.meta-item {
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
}

.importance-bar {
  display: inline-block;
  width: 40px;
  height: 4px;
  background: var(--color-bg-tertiary);
  border-radius: var(--radius-full);
  overflow: hidden;
}

.importance-fill {
  display: block;
  height: 100%;
  background: var(--color-warning);
  transition: width var(--transition-fast) var(--easing-ease-out);
}

.meta-value {
  font-weight: var(--font-weight-medium);
}

.memory-tags {
  display: flex;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.memory-time {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.memory-actions {
  display: flex;
  gap: var(--spacing-sm);
  flex-shrink: 0;
}

.pagination {
  display: flex;
  justify-content: center;
  margin-top: var(--spacing-xl);
}

.form-group {
  margin-bottom: var(--spacing-lg);
}

.form-group label {
  display: block;
  margin-bottom: var(--spacing-sm);
  color: var(--color-text-primary);
  font-weight: var(--font-weight-medium);
  font-size: var(--font-size-small);
}

.memory-detail {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.detail-header {
  padding-bottom: var(--spacing-lg);
  border-bottom: 1px solid var(--color-border);
}

.detail-badges {
  display: flex;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.detail-content {
  padding: var(--spacing-lg);
  background-color: var(--color-bg-secondary);
  border-radius: var(--radius-md);
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.detail-sections {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.detail-section {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.section-title {
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  padding-bottom: var(--spacing-sm);
  border-bottom: 1px solid var(--color-border);
}

.provenance-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: var(--spacing-md);
}

.provenance-item {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.provenance-item .label {
  color: var(--color-text-secondary);
  font-weight: var(--font-weight-medium);
  font-size: var(--font-size-small);
}

.provenance-item .value {
  color: var(--color-text-primary);
  font-size: var(--font-size-body);
}

.detail-raw {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.detail-raw p {
  margin: 0;
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.tech-grid {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: var(--spacing-xs) var(--spacing-md);
  margin: 0;
  font-size: var(--font-size-small);
}

.tech-grid dt {
  color: var(--color-text-tertiary);
}

.tech-grid dd {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.tech-grid .mono {
  font-family: var(--font-family-mono);
}

.detail-tags {
  display: flex;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.detail-meta {
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--color-border);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.detail-meta p {
  margin: var(--spacing-sm) 0;
}

@media (prefers-reduced-motion: reduce) {
  .importance-fill {
    transition: none;
  }
}
</style>
