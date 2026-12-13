<template>
  <StellaDrawer
    :visible="Boolean(view.selected) || Boolean(view.traceId)"
    :title="view.selected ? '情景详情' : '认知溯源'"
    size="620px"
    @update:visible="onVisibleChange"
  >
    <div v-if="view.selected" class="episode-drawer">
      <!-- lazy：与原先「只渲染当前分栏」一致，证据与认知分栏首次点开才挂载 -->
      <StellaTabs :model-value="view.tab" :tabs="tabs" lazy @update:model-value="switchTab">
      <template #narrative>
      <!-- 叙事 -->
      <section class="panel">
        <!-- G34 / Q21：只显示微故事；没有时显示前两句摘录。整段原始消息只在下面的折叠段里 -->
        <p class="panel-note">{{ NOTE[selectedText.state] }}</p>
        <p class="narrative" :class="{ excerpt: selectedText.isExcerpt }">{{ selectedText.text }}</p>
        <StellaCollapse v-if="selectedRaw" v-model="rawOpen" :items="[{ name: 'raw', title: '原始消息' }]">
          <template #raw>
            <p class="raw-excerpt">{{ selectedRaw }}</p>
          </template>
        </StellaCollapse>

        <dl class="facts">
          <div>
            <dt>发生时间</dt>
            <dd>{{ displayDate(view.selected.occurred_at) }}</dd>
          </div>
          <div>
            <dt>相关联系人</dt>
            <dd>
              <span v-if="view.selected.entity_ids.length" class="entity-row">
                <ContactLabel v-for="entityId in view.selected.entity_ids" :key="entityId" :entity-id="entityId" />
              </span>
              <template v-else>未记录</template>
            </dd>
          </div>
          <div>
            <dt>重要度</dt>
            <dd>{{ percent(view.selected.importance) }}</dd>
          </div>
          <div>
            <dt>保留分</dt>
            <dd>{{ view.selected.retention_score === null ? '尚未评估' : percent(view.selected.retention_score) }}</dd>
          </div>
          <div>
            <dt>保留策略</dt>
            <dd>{{ retentionLabel(view.selected.retention) }}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd>{{ view.selected.dormant ? '已休眠' : '活跃' }}</dd>
          </div>
          <div>
            <dt>证据</dt>
            <dd>{{ view.selected.evidence_count === null ? '未提供' : `${view.selected.evidence_count} 条` }}</dd>
          </div>
          <div>
            <dt>晋升产物</dt>
            <dd>{{ view.selected.promoted_semantic_count === null ? '未提供' : `${view.selected.promoted_semantic_count} 条` }}</dd>
          </div>
        </dl>
      </section>
      </template>

      <template #evidence>
      <!-- 证据 -->
      <section class="panel">
        <p v-if="!view.evidenceStarted && view.evidenceLoading" class="panel-note"><StellaSpinner size="sm" /> 正在读取证据…</p>

        <div v-if="view.evidenceError" class="panel-error" role="alert">
          <p>{{ view.evidenceError }}</p>
          <StellaButton size="sm" @click="view.loadEvidence()">重试</StellaButton>
        </div>

        <p v-else-if="view.evidenceStarted && !view.evidence.length" class="panel-note">
          该情景没有可见的原始事件。
        </p>

        <template v-else-if="view.evidence.length">
          <p class="panel-note">
            已读取 {{ view.evidence.length }} / {{ view.evidenceTotal }} 条原始事件
          </p>
          <ol class="evidence-list">
            <li v-for="item in visibleEvidence" :key="item.id">
              <time>{{ displayDate(item.occurred_at) }}</time>
              <p>{{ showRaw[item.id] ? item.content : readableContent(item.content) }}</p>
              <StellaButton
                v-if="item.content !== readableContent(item.content)"
                variant="text"
                size="sm"
                @click="toggleRaw(item.id)"
              >
                {{ showRaw[item.id] ? '显示清洗后' : '查看原文' }}
              </StellaButton>
            </li>
          </ol>
          <div class="panel-actions">
            <StellaButton
              v-if="view.evidence.length > visibleEvidenceCount"
              variant="text"
              size="sm"
              @click="visibleEvidenceCount += PAGE"
            >
              显示更多（剩余 {{ view.evidence.length - visibleEvidenceCount }}）
            </StellaButton>
            <StellaButton
              v-if="view.evidenceOffset < view.evidenceTotal"
              :loading="view.evidenceLoading"
              @click="view.loadEvidence()"
            >
              {{ view.evidenceLoading ? '正在加载…' : `继续加载（还有 ${view.evidenceTotal - view.evidenceOffset} 条）` }}
            </StellaButton>
          </div>
        </template>
      </section>
      </template>

      <template #cognition>
      <!-- 认知 -->
      <section class="panel">
        <p class="panel-note">
          这段经历让她形成了哪些认识，需要逐条核对，点「开始查找」后会慢慢列出来。
          还没核对完之前，下面没有内容不代表她什么都没记住。
        </p>

        <div class="scan-status" aria-live="polite">
          <p>
            目录已读 {{ view.directoryRead }} / {{ view.directoryTotal || '—' }}
            <span v-if="view.directoryDone">（已读完）</span>
          </p>
          <p>已核查 {{ view.checked }} 条语义记忆，命中 {{ view.cognition.length }} 条</p>
          <p v-if="unresolvedCount" class="scan-warn">有 {{ unresolvedCount }} 条核查失败或溯源不完整</p>
          <p v-if="view.cognitionComplete" class="scan-done">核查完成</p>
          <p v-else class="scan-warn">尚未核查完整</p>
        </div>

        <div v-if="view.cognitionError" class="panel-error" role="alert">
          <p>{{ view.cognitionError }}</p>
        </div>

        <ol v-if="view.cognition.length" class="cognition-list">
          <li v-for="item in view.cognition" :key="item.id">
            <p>{{ item.content }}</p>
            <p class="cognition-meta">
              置信度 {{ item.confidence === undefined ? '未记录' : percent(item.confidence) }}
              <span v-if="item.layer"> · {{ layerLabel(item.layer) }}</span>
            </p>
            <StellaButton variant="text" size="sm" @click="view.openTrace(item.id)">查看溯源</StellaButton>
          </li>
        </ol>

        <div class="panel-actions">
          <StellaButton
            variant="primary"
            :loading="view.cognitionLoading"
            :disabled="view.cognitionComplete"
            @click="view.scanCognition(false)"
          >
            {{ view.cognitionLoading ? '正在核查…' : view.checked ? '继续查找' : '开始查找' }}
          </StellaButton>
          <StellaButton
            v-if="unresolvedCount"
            :disabled="view.cognitionLoading"
            @click="view.scanCognition(true)"
          >
            重试失败项
          </StellaButton>
          <StellaButton
            v-if="view.cognitionLoading"
            @click="view.cancelCognition()"
          >
            取消
          </StellaButton>
        </div>

        <MemoryTrace v-if="view.traceId" />
      </section>
      </template>
      </StellaTabs>
    </div>

    <!--
      星图下钻 drilldown: 'trace' 只设 traceId、不选中 episode：
      这时抽屉独立承载溯源链，不走上面的情景详情分栏。
    -->
    <div v-else-if="view.traceId" class="episode-drawer">
      <MemoryTrace />
    </div>
  </StellaDrawer>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { StellaButton, StellaCollapse, StellaDrawer, StellaSpinner, StellaTabs, type StellaTab } from '@/components/ui'
import MemoryTrace from './MemoryTrace.vue'
import { useMemoryViewStore } from '@/stores/memoryView'
import { displayDate, episodeRawText, episodeText, readableContent, type EpisodeTextState } from '@/utils/memoryPresentation'
import { useContactDirectoryStore } from '@/stores/contactDirectory'
import ContactLabel from '@/components/common/ContactLabel.vue'

const PAGE = 20
const view = useMemoryViewStore()
const showRaw = ref<Record<string, boolean>>({})
const visibleEvidenceCount = ref(PAGE)
const unresolvedCount = computed(() => Object.keys(view.unresolved).length)
const rawOpen = ref<string[]>([])
const selectedText = computed(() => episodeText(view.selected ?? { summary: '' }))
const selectedRaw = computed(() => (view.selected ? episodeRawText(view.selected) : ''))
/** Q21：主文案上方的一行说明 */
const NOTE: Record<EpisodeTextState, string> = {
  narrative: '微故事',
  organizing: '正在整理成微故事，先看摘录',
  excerpt: '摘录（没能整理成微故事）'
}
// 相关联系人显示「头像 + 名字」（D25）；名录查不到时显示脱敏 ID
const directory = useContactDirectoryStore()

const tabs: StellaTab[] = [
  { name: 'narrative', label: '叙事' },
  { name: 'evidence', label: '证据' },
  { name: 'cognition', label: '认知' }
]

const visibleEvidence = computed(() => view.evidence.slice(0, visibleEvidenceCount.value))
const percent = (value: number) => `${Math.round(value * 100)}%`
const retentionLabel = (value: string) => ({ short: '短期', mid: '中期', long: '长期' }[value] ?? value)
const layerLabel = (value: string) =>
  ({ semantic: '语义层', core_profile: '核心画像', procedural: '习惯', belief: '信念' }[value] ?? '其他')

function toggleRaw(id: string) {
  showRaw.value[id] = !showRaw.value[id]
}

/** 星图可直接打开溯源，此时没有选中的情景，关闭要同时清掉 trace */
function closeDrawer() {
  if (view.selected) {
    view.closeDetail()
  } else {
    view.closeTrace()
  }
}

/** 关闭（遮罩、关闭键、Esc）时走原来的 closeDrawer；打开仍由 store 状态驱动 */
function onVisibleChange(visible: boolean) {
  if (!visible) closeDrawer()
}

function switchTab(key: string) {
  view.tab = key
  if (key === 'evidence' && !view.evidenceStarted && !view.evidenceLoading) void view.loadEvidence()
}

watch(
  () => view.selected?.id,
  () => {
    showRaw.value = {}
    rawOpen.value = []
    visibleEvidenceCount.value = PAGE
    directory.absorb(view.selected?.entities ?? [])
    void directory.load()
  },
  { immediate: true }
)
</script>

<style scoped>
.episode-drawer {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}


.panel {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.panel-note {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  line-height: var(--line-height-relaxed);
}

.panel-error {
  padding: var(--spacing-md);
  border: 1px solid var(--color-error);
  border-radius: var(--radius-md);
  color: var(--color-error);
  font-size: var(--font-size-small);
}

.panel-error p {
  margin: 0 0 var(--spacing-sm);
}

.narrative {
  margin: 0;
  font-size: var(--font-size-subhead);
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-md);
  margin: 0;
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--color-border-light);
}

.facts div {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.facts dt {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.facts dd {
  margin: 0;
  font-size: var(--font-size-body);
  overflow-wrap: anywhere;
}

.entity-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm) var(--spacing-md);
}

.narrative.excerpt {
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}

.raw-excerpt {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.evidence-list,
.cognition-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.evidence-list li,
.cognition-list li {
  padding: var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-secondary);
}

.evidence-list time {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.evidence-list p,
.cognition-list p {
  margin: var(--spacing-xs) 0;
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.cognition-meta {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.scan-status {
  padding: var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.scan-status p {
  margin: 0 0 var(--spacing-xs);
}

.scan-warn {
  color: var(--color-warning);
}

.scan-done {
  color: var(--color-success);
}

.panel-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
  align-items: center;
}

.panel-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}
</style>
