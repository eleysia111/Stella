<template>
  <div class="cognition-view">
    <div class="cognition-header">
      <h1>角色认知</h1>
      <p class="header-desc">
        她对每个人形成的看法，以及从聊天里记下的事实
      </p>
      <p v-if="!roleContextStore.hasContext" class="context-warning" role="alert">
        尚未选择角色，无法加载认知数据。
      </p>
    </div>

    <!-- 信念列表 -->
    <section class="section beliefs-section">
      <div class="section-header">
        <h2>她的看法</h2>
        <StellaButton size="sm" :loading="beliefsLoading" :disabled="!roleContextStore.hasContext" @click="loadBeliefs">
          刷新
        </StellaButton>
      </div>

      <div v-if="!roleContextStore.hasContext" class="section-placeholder">
        <p>请先在顶栏「当前伴侣」里选择要查看的角色</p>
      </div>

      <div v-else-if="beliefsLoading" class="section-loading">
        <StellaSpinner />
        加载中...
      </div>

      <div v-else-if="beliefsError" class="section-error" role="alert">
        <p class="error-message">{{ beliefsError }}</p>
        <StellaButton size="sm" @click="loadBeliefs">重试</StellaButton>
      </div>

      <div v-else-if="beliefs.length === 0" class="section-empty">
        <p>这个角色还没有信念记录</p>
      </div>

      <div v-else class="beliefs-list">
        <article v-for="belief in beliefViews" :key="belief.key" class="belief-card">
          <header class="belief-header">
            <!-- 头像 + 名字来自联系人名录（D25）；查不到时显示脱敏 ID，wxid 只在悬停提示里 -->
            <ContactLabel :entity-id="belief.subjectId" :size="32" class="belief-subject" />
            <span class="belief-updated">{{ formatTime(belief.updatedAt) }}</span>
          </header>

          <div class="belief-body">
            <!-- G31：只显示看法本身；provenance、schema、指纹、turn: 这类字段不上卡片 -->
            <p v-if="belief.current.stance" class="belief-stance">{{ belief.current.stance }}</p>
            <p v-for="extra in belief.current.extras" :key="extra" class="belief-extra">{{ extra }}</p>
            <p v-if="!belief.current.stance && !belief.current.extras.length" class="belief-placeholder">还没有形成看法。</p>

            <div v-if="belief.previous && (belief.previous.stance || belief.previous.extras.length)" class="belief-block">
              <span class="belief-label">最初</span>
              <p v-if="belief.previous.stance" class="belief-stance muted">{{ belief.previous.stance }}</p>
              <p v-for="extra in belief.previous.extras" :key="extra" class="belief-extra muted">{{ extra }}</p>
            </div>

            <p v-if="belief.history" class="belief-summary">{{ belief.history }}</p>

            <p v-if="belief.current.formedLabel || belief.current.confidence !== null || belief.current.evidenceCount" class="belief-meta">
              <span v-if="belief.current.formedLabel">{{ belief.current.formedLabel }}</span>
              <span v-if="belief.current.confidence !== null">把握 {{ Math.round(belief.current.confidence * 100) }}%</span>
              <span v-if="belief.current.evidenceCount">依据 {{ belief.current.evidenceCount }} 段经历</span>
            </p>
          </div>
        </article>

        <div v-if="beliefsTotalPages > 1" class="pagination">
          <StellaPagination
            :page="beliefsPage"
            :page-size="beliefsPageSize"
            :page-sizes="[beliefsPageSize]"
            :total="beliefsTotal"
            @update:page="handleBeliefsPageChange"
          />
        </div>
      </div>
    </section>

    <!-- 联系人事实 -->
    <section class="section facts-section">
      <div class="section-header">
        <h2>记下的事实</h2>
        <div class="facts-controls">
          <StellaSelect
            :model-value="selectedContactId"
            :options="contactOptions"
            placeholder="选择联系人"
            size="sm"
            aria-label="选择联系人"
            class="contact-select"
            :loading="contactsLoading"
            :disabled="!roleContextStore.hasContext || contactsLoading"
            @update:model-value="onContactSelect"
          />
          <StellaButton
            size="sm"
            :loading="factsLoading"
            :disabled="!selectedContactId"
            @click="loadFacts"
          >
            加载事实
          </StellaButton>
        </div>
      </div>

      <!--
        角色对 TA 的印象：LLM 按人格生成、后端缓存。
        GET 不触发模型调用；生成只能由用户点按钮显式发起（有延迟与费用）。
      -->
      <section v-if="selectedContactId" class="impression" aria-labelledby="impression-title" aria-live="polite">
        <h3 id="impression-title" class="impression-title">我对 TA 的印象</h3>

        <p v-if="impressionLoading" class="impression-state">
          <StellaSpinner size="sm" /> 读取中…
        </p>

        <div v-else-if="impressionError" class="impression-state" role="alert">
          <p class="error-message">{{ impressionError }}</p>
          <StellaButton size="sm" :loading="impressionRefreshing" @click="loadImpression">重试</StellaButton>
        </div>

        <template v-else-if="impression">
          <p v-if="impression.reason === 'insufficient_facts'" class="impression-state">
            还不够了解 TA。
          </p>

          <div v-else-if="impression.reason === 'not_generated'" class="impression-state">
            <p>还没有写下对 TA 的印象。</p>
            <StellaButton
              size="sm"
              variant="primary"
              :loading="impressionRefreshing"
              @click="refreshImpression"
            >
              写下印象
            </StellaButton>
          </div>

          <template v-else-if="impression.impression">
            <!-- 模型输出原样渲染，前端不做任何文案加工 -->
            <p class="impression-text">{{ impression.impression }}</p>
            <div class="impression-meta">
              <StellaButton
                variant="text"
                size="sm"
                :aria-pressed="highlightSources ? 'true' : 'false'"
                @click="highlightSources = !highlightSources"
              >
                依据 {{ impression.source_fact_ids.length }} 条事实
              </StellaButton>
              <span v-if="impression.generated_at">写于 {{ formatDate(impression.generated_at) }}</span>
            </div>
            <div v-if="impression.stale" class="impression-stale">
              <span>有新的事情发生，可以更新。</span>
              <StellaButton size="sm" :loading="impressionRefreshing" @click="refreshImpression">
                重新写
              </StellaButton>
            </div>
          </template>
        </template>
      </section>

      <div v-if="!selectedContactId" class="section-placeholder">
        <p>请先选择一个联系人查看其结构化事实</p>
      </div>

      <div v-else-if="factsLoading" class="section-loading">
        <StellaSpinner />
        加载中...
      </div>

      <div v-else-if="factsError" class="section-error" role="alert">
        <p class="error-message">{{ factsError }}</p>
        <StellaButton size="sm" @click="loadFacts">重试</StellaButton>
      </div>

      <div v-else-if="facts.length === 0" class="section-empty">
        <p>该联系人暂无结构化事实</p>
      </div>

      <div v-else class="facts-list">
        <article
          v-for="fact in facts"
          :key="fact.fact_id"
          class="fact-card"
          :class="{ 'is-source': highlightSources && isImpressionSource(fact) }"
        >
          <div class="fact-triple">
            <span class="fact-subject">{{ subjectText(fact.subject) }}</span>
            <span class="fact-predicate">{{ fact.predicate }}</span>
            <span class="fact-object">{{ factObjectText(fact.object) }}</span>
          </div>
          <div class="fact-meta">
            <span>置信度 {{ (fact.confidence * 100).toFixed(0) }}%</span>
            <span>生效自 {{ formatDate(fact.valid_from) }}</span>
            <span>来源 {{ fact.memory_ids.length }} 条记忆</span>
            <span v-if="fact.duplicate_count > 1">同类 {{ fact.duplicate_count }} 条</span>
          </div>
        </article>

        <div v-if="factsTotalPages > 1" class="pagination">
          <StellaPagination
            :page="factsPage"
            :page-size="factsPageSize"
            :page-sizes="[factsPageSize]"
            :total="factsTotal"
            @update:page="handleFactsPageChange"
          />
        </div>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { formatProjectDate, formatProjectDateTime } from '@/utils/time'
import { ref, computed, onMounted, watch, onBeforeUnmount } from 'vue'
import { StellaButton, StellaPagination, StellaSelect, StellaSpinner, type StellaOptionValue } from '@/components/ui'
import { useRoleContextStore } from '@/stores/roleContext'
import { getBeliefs, type Belief } from '@/api/beliefs'
import { beliefHistoryText, beliefSide, naturalValueText } from '@/utils/cognitionPresentation'
import { useContactDirectoryStore } from '@/stores/contactDirectory'
import ContactLabel from '@/components/common/ContactLabel.vue'
import { contactsService, type Fact, type ContactImpression } from '@/api/contacts'
import { factSubjectText } from '@/utils/factText'
import { failureText, isCanceled } from '@/api/response'

const roleContextStore = useRoleContextStore()

interface ContactOption {
  entity_id: string
  name: string
}

const beliefs = ref<Belief[]>([])
const beliefsLoading = ref(false)
const beliefsError = ref<string | null>(null)
const beliefsPage = ref(1)
const beliefsPageSize = 20
const beliefsTotal = ref(0)
const beliefsTotalPages = ref(0)
let beliefsAbort: AbortController | null = null

// 信念主体只给 entity_id，名字靠联系人名录解析（与时间轴同一份）
const directory = useContactDirectoryStore()

const beliefViews = computed(() => beliefs.value.map((belief: Belief) => {
  return {
    key: `${belief.subject_entity_id}-${belief.updated_at}`,
    subjectId: belief.subject_entity_id,
    updatedAt: belief.updated_at,
    current: beliefSide(belief.current),
    previous: belief.previous ? beliefSide(belief.previous) : null,
    history: beliefHistoryText(belief.history_summary, previousStance(belief))
  }
}))

function previousStance(belief: Belief): string | null {
  const stance = belief.previous?.stance
  return typeof stance === 'string' ? stance : null
}

const contacts = ref<ContactOption[]>([])
const contactOptions = computed(() => contacts.value.map(contact => ({ label: contact.name, value: contact.entity_id })))
const contactsLoading = ref(false)
const selectedContactId = ref('')
/** 事实主语是实体 id（`user`、联系人 entity_id）时显示「你」或名字，不露 id（K55 迁移前的老数据） */
function subjectText(subject: string): string {
  const id = selectedContactId.value
  const selected = id ? { entityId: id, name: contactOptions.value.find(option => option.value === id)?.label ?? directory.displayName(id) } : null
  return factSubjectText(subject, selected, entityId => directory.identity(entityId)?.display_name ?? null)
}

const facts = ref<Fact[]>([])
const factsLoading = ref(false)
const factsError = ref<string | null>(null)
const factsPage = ref(1)
const factsPageSize = 20
const factsTotal = ref(0)
const factsTotalPages = ref(0)
let factsAbort: AbortController | null = null

const impression = ref<ContactImpression | null>(null)
const impressionLoading = ref(false)
const impressionRefreshing = ref(false)
const impressionError = ref<string | null>(null)
/** 点击「依据 N 条事实」后在下方列表里标出对应事实 */
const highlightSources = ref(false)
let impressionAbort: AbortController | null = null

const impressionSourceIds = computed(() => new Set(impression.value?.source_fact_ids ?? []))

/**
 * facts 接口按语义去重后返回代表行，同一语义的全部主键在 fact_ids 里。
 * 印象的 source_fact_ids 可能命中其中任意一个，不能只比代表行的 fact_id。
 */
function isImpressionSource(fact: Fact) {
  const ids = impressionSourceIds.value
  return ids.has(fact.fact_id) || fact.fact_ids.some(id => ids.has(id))
}

async function loadImpression() {
  const context = roleContextStore.context
  const entityId = selectedContactId.value
  if (!context || !entityId) {
    impression.value = null
    impressionError.value = null
    return
  }
  impressionAbort?.abort()
  const controller = (impressionAbort = new AbortController())
  impressionLoading.value = true
  impressionError.value = null
  try {
    const result = await contactsService.getImpression(entityId, context.role_id, controller.signal)
    if (controller.signal.aborted) return
    impression.value = result
  } catch (error) {
    if (!isCanceled(error) && !controller.signal.aborted) impressionError.value = failureText(error)
  } finally {
    if (impressionAbort === controller) impressionLoading.value = false
  }
}

/** 显式生成：一次模型调用。失败（含 503 PROVIDER_UNAVAILABLE）只报错，保留原印象，不降级成假文案 */
async function refreshImpression() {
  const context = roleContextStore.context
  const entityId = selectedContactId.value
  if (!context || !entityId || impressionRefreshing.value) return
  impressionAbort?.abort()
  const controller = (impressionAbort = new AbortController())
  impressionRefreshing.value = true
  impressionError.value = null
  try {
    const result = await contactsService.refreshImpression(entityId, context.role_id, controller.signal)
    if (controller.signal.aborted) return
    impression.value = result
  } catch (error) {
    if (!isCanceled(error) && !controller.signal.aborted) impressionError.value = failureText(error)
  } finally {
    if (impressionAbort === controller) impressionRefreshing.value = false
  }
}

function resetImpression() {
  impressionAbort?.abort()
  impressionAbort = null
  impression.value = null
  impressionError.value = null
  impressionLoading.value = false
  impressionRefreshing.value = false
  highlightSources.value = false
}

async function loadBeliefs() {
  const context = roleContextStore.context
  if (!context) {
    beliefsError.value = null
    beliefs.value = []
    return
  }

  beliefsAbort?.abort()
  const controller = (beliefsAbort = new AbortController())
  beliefsLoading.value = true
  beliefsError.value = null

  try {
    const page = await getBeliefs(
      {
        roleId: context.role_id,
        page: beliefsPage.value,
        pageSize: beliefsPageSize
      },
      controller.signal
    )
    if (controller.signal.aborted) return
    beliefs.value = page.items
    // D25 §3.4：信念自带 subject 身份块时并进名录；名录失败不影响信念本身，查不到的主体显示脱敏 ID
    directory.absorb(page.items.map(item => item.subject))
    void directory.load()
    beliefsTotal.value = page.total
    beliefsTotalPages.value = Math.ceil(page.total / beliefsPageSize)
  } catch (error) {
    if (!isCanceled(error) && !controller.signal.aborted) {
      beliefsError.value = failureText(error)
    }
  } finally {
    if (beliefsAbort === controller) beliefsLoading.value = false
  }
}

async function loadContacts() {
  const context = roleContextStore.context
  if (!context) {
    contacts.value = []
    return
  }

  contactsLoading.value = true
  try {
    // 通讯录 + 关系投影：渠道或导入来的人只在关系投影里（与社交页「聊天里认识的人」同源）
    const [catalog, projection] = await Promise.all([
      contactsService.getContactsList({
        role_id: context.role_id,
        page: 1,
        pageSize: 100
      }),
      // 投影读失败时下拉仍给出通讯录里的人；投影错误由社交页负责报出
      contactsService.getRelationshipList(context.role_id, 0)
        .catch(() => ({ contacts: [] as Record<string, unknown>[] }))
    ])
    const items = Array.isArray(catalog.items) ? catalog.items : []
    const options = new Map<string, ContactOption>()
    // 名字统一走联系人名录（D25 身份块）：通讯录条目和关系列表都并进去，下拉和信念主体用同一个名字
    directory.absorb(projection.contacts, true)
    // 通讯录名是第 1 级（D25 §2.1），K38 之前的条目没有 display_name 时就是 name
    directory.absorb(items.map(item => ({
      ...item, display_name: item.display_name || item.name, display_name_source: item.display_name_source ?? 'address_book'
    })))
    for (const item of items) {
      const id = item.entity_id || item.id
      options.set(id, { entity_id: id, name: item.display_name || item.name || directory.displayName(id) })
    }
    for (const raw of projection.contacts as Record<string, any>[]) {
      const id = raw.entity_id as string | undefined
      if (id && !options.has(id)) options.set(id, { entity_id: id, name: directory.displayName(id) })
    }
    contacts.value = [...options.values()]
  } catch (error) {
    if (!isCanceled(error)) contacts.value = []
  } finally {
    contactsLoading.value = false
  }
}

async function loadFacts() {
  const context = roleContextStore.context
  if (!context || !selectedContactId.value) {
    facts.value = []
    return
  }

  factsAbort?.abort()
  const controller = (factsAbort = new AbortController())
  factsLoading.value = true
  factsError.value = null

  try {
    const page = await contactsService.getFacts(
      selectedContactId.value,
      context.role_id,
      factsPage.value,
      factsPageSize,
      controller.signal
    )
    if (controller.signal.aborted) return
    facts.value = page.items
    factsTotal.value = page.total
    factsTotalPages.value = Math.ceil(page.total / factsPageSize)
  } catch (error) {
    if (!isCanceled(error) && !controller.signal.aborted) {
      factsError.value = failureText(error)
    }
  } finally {
    if (factsAbort === controller) factsLoading.value = false
  }
}

/** StellaSelect 只发 update:modelValue：值真正变化时才走原来的切换流程（等同 ElSelect 的 change） */
function onContactSelect(value: StellaOptionValue | StellaOptionValue[] | null | undefined) {
  const next = typeof value === 'string' ? value : ''
  if (next === selectedContactId.value) return
  selectedContactId.value = next
  handleContactChange()
}

function handleContactChange() {
  factsPage.value = 1
  resetImpression()
  loadFacts()
  // 只读缓存，不会触发模型调用
  loadImpression()
}

function handleBeliefsPageChange(page: number) {
  beliefsPage.value = page
  loadBeliefs()
}

function handleFactsPageChange(page: number) {
  factsPage.value = page
  loadFacts()
}

function abortAll() {
  beliefsAbort?.abort()
  factsAbort?.abort()
  impressionAbort?.abort()
  beliefsAbort = null
  factsAbort = null
  impressionAbort = null
}

function resetScopedState() {
  beliefs.value = []
  beliefsTotal.value = 0
  beliefsTotalPages.value = 0
  beliefsError.value = null
  beliefsPage.value = 1

  facts.value = []
  factsTotal.value = 0
  factsTotalPages.value = 0
  factsError.value = null
  factsPage.value = 1

  resetImpression()
  selectedContactId.value = ''
  contacts.value = []
}

watch(
  () => roleContextStore.context,
  (next, prev) => {
    const changed = next?.role_id !== prev?.role_id
    if (!changed) return
    abortAll()
    resetScopedState()
    if (next) {
      loadBeliefs()
      loadContacts()
    }
  },
  { flush: 'sync' }
)

onMounted(() => {
  if (roleContextStore.hasContext) {
    loadBeliefs()
    loadContacts()
  }
})

onBeforeUnmount(abortAll)

/** G31：对象、列表写成自然文字（顿号、逗号连接），不打印 JSON */
function factObjectText(value: unknown): string {
  return naturalValueText(value) || '—'
}

function formatTime(isoString: string): string {
  const date = new Date(isoString)
  return Number.isNaN(date.getTime())
    ? isoString
    : formatProjectDateTime(date, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function formatDate(dateString: string): string {
  const date = new Date(dateString)
  return Number.isNaN(date.getTime()) ? dateString : formatProjectDate(date)
}
</script>

<style scoped>
.cognition-view {
  padding: var(--spacing-xl);
  height: 100%;
  overflow-y: auto;
}

.cognition-header {
  margin-bottom: var(--spacing-xl);
}

.cognition-header h1 {
  font-size: var(--font-size-h3);
  font-weight: var(--font-weight-bold);
  color: var(--color-text-primary);
  margin: 0 0 var(--spacing-xs) 0;
}

.header-desc {
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
  margin: 0;
}

.context-warning {
  margin-top: var(--spacing-sm);
  padding: var(--spacing-sm) var(--spacing-md);
  border-left: 2px solid var(--color-warning);
  background: transparent;
  color: var(--color-warning);
  font-size: var(--font-size-small);
  border-radius: var(--radius-sm);
}

.section {
  margin-bottom: var(--spacing-2xl);
}

.section-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-md);
  margin-bottom: var(--spacing-lg);
  flex-wrap: wrap;
}

.section-header h2 {
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
  margin: 0;
}

.facts-controls {
  display: flex;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.section-loading,
.section-error,
.section-empty,
.section-placeholder {
  padding: var(--spacing-xl);
  text-align: center;
  color: var(--color-text-secondary);
  background-color: var(--glass-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
}

.section-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-sm);
}

.error-message {
  color: var(--color-error);
  margin-bottom: var(--spacing-md);
}

.beliefs-list,
.facts-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.belief-card,
.fact-card {
  background-color: var(--glass-bg);
  backdrop-filter: blur(var(--glass-blur));
  -webkit-backdrop-filter: blur(var(--glass-blur));
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-lg);
  padding: var(--spacing-lg);
  transition: border-color var(--transition-fast) var(--easing-ease-out);
}

/* 印象的来源事实：只换 1px 边框色，不填充、不发光 */
.fact-card.is-source {
  border-color: var(--color-primary-cyan);
}

/* 印象 */
.impression {
  margin-bottom: var(--spacing-lg);
  padding: var(--spacing-lg);
  background: var(--glass-bg);
  backdrop-filter: blur(var(--glass-blur));
  -webkit-backdrop-filter: blur(var(--glass-blur));
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-lg);
}

.impression-title {
  margin: 0 0 var(--spacing-md);
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.impression-state {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--spacing-sm);
  margin: 0;
  color: var(--color-text-tertiary);
}

.impression-state p {
  margin: 0;
}

.impression-text {
  margin: 0 0 var(--spacing-md);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-primary);
  white-space: pre-wrap;
}

.impression-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-md);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.contact-select {
  width: 200px;
}


.impression-stale {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-md);
  margin-top: var(--spacing-md);
  padding-top: var(--spacing-sm);
  border-top: 1px solid var(--color-border-light);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

@media (prefers-reduced-motion: reduce) {
  .fact-card {
    transition: none;
  }
}

.belief-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm) var(--spacing-md);
  margin-bottom: var(--spacing-md);
  padding-bottom: var(--spacing-sm);
  border-bottom: 1px solid var(--color-border);
}

.belief-subject {
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-medium);
}

.belief-stance {
  margin: 0;
  line-height: var(--line-height-relaxed);
  color: var(--color-text-primary);
}

.belief-stance.muted {
  color: var(--color-text-secondary);
}

.belief-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-md);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.belief-updated {
  margin-left: auto;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  font-family: var(--font-family-mono);
}

.belief-body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.belief-block {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.belief-label {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.belief-extra {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-primary);
  line-height: var(--line-height-normal);
}

.belief-extra.muted {
  color: var(--color-text-secondary);
}

.belief-placeholder {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.belief-summary {
  margin: 0;
  padding: var(--spacing-sm);
  background-color: transparent;
  border-left: 2px solid var(--color-primary-cyan);
  border-radius: var(--radius-sm);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
  line-height: var(--line-height-relaxed);
}

.fact-triple {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  margin-bottom: var(--spacing-md);
  flex-wrap: wrap;
}

.fact-subject,
.fact-object {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
  padding: var(--spacing-xs) var(--spacing-md);
  background-color: var(--color-bg-tertiary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
}

.fact-predicate {
  font-size: var(--font-size-body);
  color: var(--color-primary-cyan);
  font-weight: var(--font-weight-medium);
}

.fact-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-md);
  padding-top: var(--spacing-sm);
  border-top: 1px solid var(--color-border);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.pagination {
  margin-top: var(--spacing-lg);
  display: flex;
  justify-content: center;
}
</style>
