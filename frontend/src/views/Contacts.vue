<template>
  <div class="page-container contacts-page">
    <!-- 角色未确定：不加载、不提交 -->
    <div v-if="!roleContextStore.hasContext" class="scope-gate">
      <img
        src="@/assets/images/empty_states/empty_state_contacts.png"
        alt="未选择角色"
        class="gate-icon"
      />
      <h3>还没有选择要查看的角色</h3>
      <p>联系人属于某个角色。请在顶栏「当前伴侣」里选一个角色，或等待桌面宿主绑定运行中的伴侣。</p>
    </div>

    <template v-else>
      <div class="contacts-header">
        <!-- StellaSearchInput 自带 300ms 防抖，回写后再发请求，与原先手写的防抖等价 -->
        <StellaSearchInput
          :model-value="searchInput"
          class="search-bar"
          placeholder="搜索联系人名称或描述"
          aria-label="搜索联系人"
          @update:model-value="onSearchChange"
        />
        <StellaButton variant="primary" :icon="Plus" @click="openAddDialog">新增联系人</StellaButton>
      </div>

      <div class="filters-row">
        <div class="filter-group">
          <span class="filter-label">排序</span>
          <StellaSelect
            v-model="sortBy"
            :options="SORT_OPTIONS"
            size="sm"
            class="filter-select"
            aria-label="当前页排序"
          />
          <span class="filter-hint">仅作用于当前页</span>
        </div>
      </div>

      <div v-if="pageTags.length > 0" class="tags-filter">
        <span class="filter-label">标签</span>
        <!-- 选中是「填充型选中」：紫色实心（积木规范 §3.1） -->
        <StellaButton
          v-for="tag in pageTags"
          :key="tag"
          size="sm"
          :variant="selectedTags.includes(tag) ? 'primary' : 'secondary'"
          :aria-pressed="selectedTags.includes(tag) ? 'true' : 'false'"
          @click="toggleTag(tag)"
        >
          {{ tag }}
        </StellaButton>
        <span class="filter-hint">仅筛选当前页</span>
      </div>

      <StellaAlert
        v-if="projectionError"
        :key="projectionError"
        type="error"
        :title="projectionError"
      />
      <div v-if="projectionError" class="state-retry">
        <StellaButton variant="text" size="sm" @click="loadRelationshipData">重试读取关系投影</StellaButton>
      </div>

      <div v-if="contactsStore.isLoading" class="state-note" aria-live="polite">
        <StellaSpinner /> 正在加载联系人…
      </div>

      <div v-else-if="contactsStore.error" class="state-note state-error" role="alert">
        <p>{{ contactsStore.error }}</p>
        <StellaButton size="sm" @click="contactsStore.fetchContacts()">重试</StellaButton>
      </div>

      <div v-else-if="visibleContacts.length === 0 && !channelSections.length" class="empty-state">
        <StellaEmpty
          :illustration="searchInput ? 'search' : 'contacts'"
          :title="emptyCopy.title"
          :description="emptyCopy.description"
        />
      </div>

      <div v-else-if="visibleContacts.length" class="contacts-list">
        <StellaGlassCard v-for="contact in visibleContacts" :key="contact.id" hoverable padding="md">
          <article class="contact-card">
            <StellaAvatar :name="contact.name" :src="avatarOf(contact)" :size="40" />
            <div class="contact-info">
              <div class="contact-header-row">
                <h4 class="contact-name">{{ contact.name }}</h4>
                <StellaBadge
                  v-if="getContactTier(contact)"
                  v-bind="tierBadge(getContactTier(contact))"
                  :text="formatTier(getContactTier(contact))"
                />
              </div>

              <p v-if="contact.description" class="contact-desc">{{ contact.description }}</p>

              <div v-if="getContactEmotion(contact) || getContactLastUpdated(contact)" class="contact-meta">
                <span v-if="getContactEmotion(contact)" class="meta-item">
                  {{ formatEmotion(getContactEmotion(contact)) }}
                </span>
                <span v-if="getContactLastUpdated(contact)" class="meta-item">
                  更新于 {{ formatRelativeDate(getContactLastUpdated(contact)) }}
                </span>
              </div>

              <div v-if="contact.tags && contact.tags.length" class="contact-tags">
                <StellaBadge v-for="tag in contact.tags" :key="tag" :text="tag" />
              </div>
            </div>
            <div class="contact-actions">
              <StellaButton variant="ghost" size="sm" @click="openDetailDialog(contact)">查看</StellaButton>
              <StellaButton variant="ghost" size="sm" @click="openEditDialog(contact)">编辑</StellaButton>
              <StellaButton variant="danger" size="sm" @click="confirmDelete(contact)">删除</StellaButton>
            </div>
          </article>
        </StellaGlassCard>
      </div>

      <!-- 分页只管上面的通讯录；下面「聊天里认识的人」是整份读回的 -->
      <div v-if="totalPages > 1" class="pagination">
        <StellaPagination
          :page="contactsStore.currentPage"
          :page-size="contactsStore.pageSize"
          :page-sizes="[contactsStore.pageSize]"
          :total="contactsStore.totalCount"
          :disabled="contactsStore.isLoading"
          @update:page="goToPage"
        />
      </div>

      <!--
        只在聊天里出现过、没有加进通讯录的人和群（渠道或导入来的），来自关系列表 /v1/contacts/list。
        名字和头像按 D25 由后端解析好；群单独一组。只能查看，不提供编辑删除（不在手动目录里）。
      -->
      <section
        v-for="section in channelSections"
        :key="section.key"
        class="channel-contacts"
        :aria-labelledby="`channel-contacts-${section.key}`"
      >
        <h3 :id="`channel-contacts-${section.key}`" class="channel-contacts__title">{{ section.title }}（{{ section.list.length }}）</h3>
        <p class="channel-contacts__hint">{{ section.hint }}</p>
        <div class="contacts-list">
          <StellaGlassCard v-for="contact in section.list" :key="contact.id" hoverable padding="md">
            <article class="contact-card">
              <StellaAvatar :name="contact.name" :src="avatarOf(contact)" :size="40" />
              <div class="contact-info">
                <div class="contact-header-row">
                  <!-- 只有脱敏 ID（微信用户 ··ab12）时弱化成辅助色，但不用等宽字；wxid 只在悬停提示里 -->
                  <h4
                    class="contact-name"
                    :class="{ 'contact-name--masked': contact.display_name_source === 'masked_id' }"
                    :title="entityIdOf(contact)"
                  >
                    {{ contact.name }}
                  </h4>
                  <StellaBadge
                    v-if="getContactTier(contact)"
                    v-bind="tierBadge(getContactTier(contact))"
                    :text="formatTier(getContactTier(contact))"
                  />
                </div>
                <div v-if="getContactEmotion(contact) || getContactLastUpdated(contact)" class="contact-meta">
                  <span v-if="getContactEmotion(contact)" class="meta-item">
                    {{ formatEmotion(getContactEmotion(contact)) }}
                  </span>
                  <span v-if="getContactLastUpdated(contact)" class="meta-item">
                    更新于 {{ formatRelativeDate(getContactLastUpdated(contact)) }}
                  </span>
                </div>
              </div>
              <div class="contact-actions">
                <StellaButton variant="ghost" size="sm" @click="openDetailDialog(contact)">查看</StellaButton>
              </div>
            </article>
          </StellaGlassCard>
        </div>
      </section>

    </template>

    <!-- 新增 / 编辑：只提交后端契约字段 -->
    <StellaModal
      v-model:visible="dialogVisible"
      :title="editingContact ? '编辑联系人' : '新增联系人'"
      width="500px"
    >
      <form id="contact-form" @submit.prevent="saveContact">
        <div class="form-group">
          <label>名称 *</label>
          <StellaInput v-model="formData.name" placeholder="联系人名称" aria-label="名称" />
        </div>

        <div class="form-group">
          <label>实体 ID</label>
          <StellaInput
            v-model="formData.entity_id"
            placeholder="关联的 Core 实体标识，如 wxid_xxx"
            aria-label="实体 ID"
          />
        </div>

        <div class="form-group">
          <label>标签</label>
          <StellaSelect
            :model-value="formData.tags"
            :options="tagOptions"
            multiple
            allow-create
            placeholder="选择或新建标签"
            aria-label="标签"
            @update:model-value="onTagsChange"
          />
        </div>

        <div class="form-group">
          <label>描述</label>
          <StellaTextarea v-model="formData.description" :rows="4" placeholder="备注或描述" aria-label="描述" />
        </div>
      </form>
      <template #footer>
        <StellaButton @click="dialogVisible = false">取消</StellaButton>
        <StellaButton
          variant="primary"
          native-type="submit"
          form="contact-form"
          :loading="contactsStore.isSaving"
        >
          {{ contactsStore.isSaving ? '正在保存…' : editingContact ? '保存修改' : '创建联系人' }}
        </StellaButton>
      </template>
    </StellaModal>

    <!-- 详情：关系、情绪、证据 -->
    <StellaModal v-model:visible="detailDialogVisible" title="联系人详情" width="720px">
      <div v-if="selectedContact" class="detail-content">
        <div class="detail-header">
          <StellaAvatar :name="selectedContact.name" :src="avatarOf(selectedContact)" :size="64" />
          <div class="detail-title-area">
            <h3>{{ selectedContact.name }}</h3>
            <StellaBadge v-if="selectedContact.kind === 'group'" size="md" text="群聊" />
            <StellaBadge
              v-if="currentRelationship"
              v-bind="tierBadge(currentRelationship.tier)"
              size="md"
              :text="formatTier(currentRelationship.tier)"
            />
          </div>
        </div>

        <div class="detail-sections">
          <div class="detail-section">
            <h4 class="section-title">基本信息</h4>
            <div class="detail-field">
              <span class="label">名字来自</span>
              <span class="value">{{ nameSourceText(selectedContact) }}</span>
            </div>
            <div v-if="selectedContact.tags?.length" class="detail-field">
              <span class="label">标签</span>
              <div class="tags-list">
                <StellaBadge v-for="tag in selectedContact.tags" :key="tag" :text="tag" />
              </div>
            </div>
            <div v-if="selectedContact.description" class="detail-field">
              <span class="label">描述</span>
              <p class="value notes">{{ selectedContact.description }}</p>
            </div>
            <div v-if="!isChannelOnly(selectedContact)" class="detail-field">
              <span class="label">创建 / 更新</span>
              <span class="value">
                {{ formatDate(selectedContact.createdAt) }} / {{ formatDate(selectedContact.updatedAt) }}
              </span>
            </div>
          </div>

          <!-- D26 §8 / G33：私聊最近一次收尾，让人知道她不回是因为聊完了，不是卡住了 -->
          <div v-if="currentClosure" class="detail-section">
            <h4 class="section-title">最近一次收尾</h4>
            <div class="closure-row">
              <StellaBadge :text="currentClosure.state === 'linger' ? '她简短收了个尾' : '已收尾，她没有再回'" />
              <span class="value">{{ currentClosure.summary }}</span>
            </div>
            <p class="section-empty-note">{{ closureNote(currentClosure) }}</p>
          </div>

          <!-- D25 §3.3：人「出现过的群」，点一下打开那个群；群自己没有这一节 -->
          <div v-if="selectedContact.kind !== 'group' && currentRelationship" class="detail-section">
            <h4 class="section-title">出现过的群</h4>
            <p v-if="!currentGroups.length" class="section-empty-note">没有在群里和她说过话。</p>
            <ul v-else class="group-list">
              <li v-for="group in currentGroups" :key="group.entity_id">
                <StellaButton variant="text" size="sm" @click="openGroup(group)">{{ group.display_name }}</StellaButton>
                <span v-if="group.last_seen_at" class="group-seen">最近 {{ formatRelativeDate(group.last_seen_at) }}</span>
              </li>
            </ul>
          </div>

          <div v-if="detailLoading" class="state-note" aria-live="polite">
            <StellaSpinner /> 正在读取关系数据…
          </div>

          <div v-else-if="detailError" class="state-note state-error" role="alert">
            <p>{{ detailError }}</p>
            <StellaButton size="sm" @click="loadDetailData">重试</StellaButton>
          </div>

          <div v-if="currentRelationship" class="detail-section">
            <h4 class="section-title">关系状态</h4>
            <div class="detail-field">
              <span class="label">关系层级</span>
              <span class="value tier-value" :class="`tier-${currentRelationship.tier}`">
                {{ formatTier(currentRelationship.tier) }}
                <span v-if="currentRelationship.derived_tier" class="tier-desc">
                  — {{ currentRelationship.derived_tier }}
                </span>
              </span>
            </div>
            <div v-if="currentRelationship.last_updated" class="detail-field">
              <span class="label">最后更新</span>
              <span class="value">{{ formatDate(currentRelationship.last_updated) }}</span>
            </div>
            <div v-if="currentRelationship.evidence_count" class="detail-field">
              <span class="label">证据数量</span>
              <span class="value">{{ currentRelationship.evidence_count }} 条</span>
            </div>
            <div v-if="currentRelationship.dimensions" class="detail-field">
              <span class="label">关系维度</span>
              <div class="dimensions-grid">
                <span v-for="(value, key) in currentRelationship.dimensions" :key="key" class="dimension-item">
                  {{ formatDimensionKey(key) }}: {{ (value * 100).toFixed(0) }}%
                </span>
              </div>
            </div>
          </div>

          <div v-if="currentEmotion" class="detail-section">
            <h4 class="section-title">情绪状态</h4>
            <div v-if="currentEmotion.current_emotion" class="detail-field">
              <span class="label">当前情绪</span>
              <div class="emotions-grid">
                <span v-for="(value, key) in currentEmotion.current_emotion" :key="key" class="emotion-item">
                  {{ formatEmotionKey(key) }}: {{ (value * 100).toFixed(0) }}%
                </span>
              </div>
            </div>
            <div v-if="currentEmotion.emotion_trend" class="detail-field">
              <span class="label">趋势</span>
              <span class="value trend-value" :class="`trend-${currentEmotion.emotion_trend}`">
                {{ formatEmotionTrend(currentEmotion.emotion_trend) }}
              </span>
            </div>
            <div v-if="currentEmotion.last_updated" class="detail-field">
              <span class="label">更新时间</span>
              <span class="value">{{ formatDate(currentEmotion.last_updated) }}</span>
            </div>
          </div>

          <div v-if="currentEvidence.length > 0 || evidenceLoading || evidenceError" class="detail-section">
            <h4 class="section-title">
              关系证据
              <span class="section-count">已读取 {{ currentEvidence.length }} / {{ evidenceTotal }} 条</span>
            </h4>

            <div v-if="evidenceError" class="state-note state-error" role="alert">
              <p>{{ evidenceError }}</p>
              <StellaButton size="sm" @click="loadEvidenceMore">重试</StellaButton>
            </div>

            <div v-else class="evidence-timeline">
              <div v-for="(evidence, idx) in currentEvidence" :key="`${evidence.timestamp}-${idx}`" class="evidence-item">
                <div class="evidence-dot" aria-hidden="true"></div>
                <div class="evidence-content">
                  <div class="evidence-time">{{ formatDate(evidence.timestamp) }}</div>
                  <div class="evidence-type">{{ evidence.event_type }}</div>
                  <div class="evidence-summary">{{ evidence.evidence_summary }}</div>
                  <div v-if="evidence.importance" class="evidence-meta">
                    重要度: {{ (evidence.importance * 100).toFixed(0) }}%
                    <template v-if="evidence.impact">
                      · 影响: {{ evidence.impact.dimension }}
                      {{ evidence.impact.change > 0 ? '+' : '' }}{{ (evidence.impact.change * 100).toFixed(1) }}%
                    </template>
                  </div>
                </div>
              </div>
            </div>

            <div v-if="evidenceOffset < evidenceTotal">
              <StellaButton :loading="evidenceLoading" @click="loadEvidenceMore">
                {{ evidenceLoading ? '正在加载…' : `继续加载（还有 ${evidenceTotal - evidenceOffset} 条）` }}
              </StellaButton>
            </div>
          </div>

          <!-- wxid 这类机器 ID 收在折叠区（D25 §7），排查问题时才需要 -->
          <StellaCollapse v-model="techOpen" :items="TECH_ITEMS">
            <template #tech>
              <div class="detail-field">
                <span class="label">微信 ID</span>
                <span class="value mono">{{ entityIdOf(selectedContact) || '未绑定' }}</span>
              </div>
            </template>
          </StellaCollapse>
        </div>
      </div>
    </StellaModal>

    <StellaModal v-model:visible="deleteDialogVisible" title="删除联系人" width="400px">
      <p v-if="contactToDelete" class="delete-confirm">
        确认删除联系人 <strong>{{ contactToDelete.name }}</strong>？
      </p>
      <template #footer>
        <StellaButton @click="deleteDialogVisible = false">取消</StellaButton>
        <StellaButton variant="danger" @click="removeContact">删除</StellaButton>
      </template>
    </StellaModal>
  </div>
</template>

<script setup lang="ts">
import { formatProjectDateTime } from '@/utils/time'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useLiveRefresh } from '@/composables/useLiveRefresh'
import { useContactsStore } from '@/stores/contacts'
import { useRoleContextStore } from '@/stores/roleContext'
import { useDesktopHostStore } from '@/stores/desktopHost'
import { useContactDirectoryStore } from '@/stores/contactDirectory'
import { Plus } from '@element-plus/icons-vue'
import {
  feedback,
  StellaAlert,
  StellaAvatar,
  StellaBadge,
  StellaButton,
  StellaCollapse,
  StellaEmpty,
  StellaGlassCard,
  StellaInput,
  StellaModal,
  StellaPagination,
  StellaSearchInput,
  StellaSelect,
  StellaSpinner,
  StellaTextarea,
  type StellaCollapseItem,
  type StellaOption,
  type StellaOptionValue,
  type StellaStatus
} from '@/components/ui'
import {
  Contact as ApiContact,
  RelationshipState,
  EmotionState,
  RelationshipEvidence,
  contactGroupsOf,
  contactIdentityOf,
  conversationClosureOf,
  contactsService,
  evidenceDedupeKey,
  type ContactGroupRef,
  type ConversationClosure,
  type DisplayNameSource
} from '@/api/contacts'
import { failureText, isCanceled, requestFailure } from '@/api/response'

type Contact = ApiContact

interface FormData {
  name: string
  tags: string[]
  description: string
  entity_id?: string
}

const contactsStore = useContactsStore()
const desktopHost = useDesktopHostStore()
const directory = useContactDirectoryStore()

/**
 * 空状态说清原因（F-V7，V1.0.1 审计 §1.1）：联系人只从聊天渠道来，
 * 桌面版的本地服务不接微信（ready 帧 capabilities.channels = false）时必然为空，不是数据丢了。
 */
const emptyCopy = computed(() => {
  if (searchInput.value) return { title: '没有匹配的联系人', description: '换个关键词，或清空搜索查看全部。' }
  // 桌面版不接微信时，没有导入过数据的角色必然没有联系人（D24 起没有「本机」范围）
  if (!desktopHost.channels) {
    return {
      title: '桌面版暂时没有联系人',
      description: '联系人来自聊天渠道，桌面版暂不接入微信，所以这里是空的，不是数据丢失。需要的话可以手动新增联系人。'
    }
  }
  return { title: '暂无联系人', description: '联系人来自聊天渠道里和她说过话的人；也可以手动新增第一个联系人。' }
})
const roleContextStore = useRoleContextStore()

const SORT_OPTIONS: StellaOption[] = [
  { label: '名称 A-Z', value: 'name' },
  { label: '名称 Z-A', value: 'name-desc' },
  { label: '最近更新', value: 'recent' },
  { label: '关系层级', value: 'tier' }
]

const searchInput = ref('')
const sortBy = ref<string>('name')
const selectedTags = ref<string[]>([])

const dialogVisible = ref(false)
const detailDialogVisible = ref(false)
const deleteDialogVisible = ref(false)

const editingContact = ref<Contact | null>(null)
const selectedContact = ref<Contact | null>(null)
const contactToDelete = ref<Contact | null>(null)

const formData = ref<FormData>({ name: '', tags: [], description: '', entity_id: '' })

const relationshipMap = ref<Map<string, RelationshipState>>(new Map())
const emotionMap = ref<Map<string, EmotionState>>(new Map())
const currentRelationship = ref<RelationshipState | null>(null)
/** D26 §8：最近一次收尾（只有人有） */
const currentClosure = computed(() => conversationClosureOf(currentRelationship.value?.closure))

/** 收尾之后会怎样：对方再说什么她会回，主动消息停到什么时候；时间经 utils/time 按 Asia/Shanghai 写 */
function closureNote(closure: ConversationClosure, now = new Date()): string {
  const base = '对方再提问、分享新鲜事或者隔久一点再说话，她会照常回。'
  const until = closure.proactive_hold_until ? new Date(closure.proactive_hold_until) : null
  if (!until || Number.isNaN(until.getTime()) || until.getTime() <= now.getTime()) return base
  const when = formatProjectDateTime(until, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
  return `${base}${when} 之前她不会主动找 TA。`
}

/** D25 §3.3「出现过的群」 */
const currentGroups = computed<ContactGroupRef[]>(() => contactGroupsOf(currentRelationship.value?.groups))
const currentEmotion = ref<EmotionState | null>(null)
const currentEvidence = ref<RelationshipEvidence[]>([])
const evidenceTotal = ref(0)
const evidenceOffset = ref(0)
const evidenceLoading = ref(false)
const evidenceError = ref<string | null>(null)
const detailLoading = ref(false)
const detailError = ref<string | null>(null)
const projectionError = ref<string | null>(null)

let listGeneration = 0
let listAbort: AbortController | null = null
let detailGeneration = 0
let detailAbort: AbortController | null = null

const entityIdOf = (contact: Contact): string =>
  contact.entity_id || (contact.profile?.entity_id as string | undefined) || contact.id

/** 头像经名录取成 blob URL；404 或没有头像时 StellaAvatar 退回首字色块 */
function avatarOf(contact: Contact): string | null {
  const id = contact.entity_id || (contact.profile?.entity_id as string | undefined)
  return id ? directory.avatarSrc(id) : null
}

/** 只在聊天里出现过、不在通讯录里的人和群：没有手动目录的创建时间，详情里不显示 */
const isChannelOnly = (contact: Contact) => contact.management_only === false

const NAME_SOURCE_TEXT: Record<DisplayNameSource, string> = {
  address_book: '你在通讯录里填的名字',
  channel_remark: '你在微信里给 TA 的备注',
  channel_nickname: '微信昵称',
  channel_group_nickname: 'TA 在群里的群昵称',
  masked_id: '还没读到名字，先显示微信 ID 的末 4 位'
}

function nameSourceText(contact: Contact): string {
  // 群没有备注，第 3 级就是群名（D25 §2.1）
  if (contact.kind === 'group' && contact.display_name_source === 'channel_nickname') return '群名'
  if (contact.display_name_source) return NAME_SOURCE_TEXT[contact.display_name_source]
  // 通讯录条目：名字就是这里填的
  return NAME_SOURCE_TEXT.address_book
}

const TECH_ITEMS: StellaCollapseItem[] = [{ name: 'tech', title: '技术信息' }]
const techOpen = ref<string[]>([])

const availableTags = computed(() => {
  const all = new Set<string>()
  contactsStore.contacts.forEach(contact => contact.tags?.forEach(tag => all.add(tag)))
  return Array.from(all).sort()
})

/** 已有标签 + 本次新建但还没保存的标签，都要出现在选项里，否则多选框显示不出来 */
const tagOptions = computed<StellaOption[]>(() =>
  Array.from(new Set([...availableTags.value, ...formData.value.tags])).map(tag => ({ label: tag, value: tag }))
)

function onTagsChange(value: StellaOptionValue | StellaOptionValue[] | null | undefined) {
  formData.value.tags = Array.isArray(value) ? value.map(String) : []
}

/** 关系层级 → 徽标颜色。蓝色不进新积木（积木规范 §3.1），熟人改用 info 青。 */
const TIER_STATUS: Record<string, StellaStatus> = { close: 'success', familiar: 'info', casual: 'warning' }

function tierBadge(tier?: string): { status: StellaStatus } | { tone: 'neutral' } {
  const status = TIER_STATUS[tier ?? '']
  return status ? { status } : { tone: 'neutral' }
}

const pageTags = computed(() => {
  const tags = new Set<string>()
  contactsStore.contacts.forEach(contact => contact.tags?.forEach(tag => tags.add(tag)))
  return Array.from(tags).sort()
})

const tierOrder: Record<string, number> = { close: 4, familiar: 3, casual: 2, stranger: 1, unknown: 0 }

/** 服务端只支持 search；排序与标签明确限定在当前页。 */
const visibleContacts = computed(() => {
  let list = contactsStore.contacts
  if (selectedTags.value.length) {
    list = list.filter(contact => selectedTags.value.some(tag => contact.tags?.includes(tag)))
  }
  const sorted = [...list]
  if (sortBy.value === 'name') sorted.sort((a, b) => a.name.localeCompare(b.name))
  else if (sortBy.value === 'name-desc') sorted.sort((a, b) => b.name.localeCompare(a.name))
  else if (sortBy.value === 'recent') {
    sorted.sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime())
  } else if (sortBy.value === 'tier') {
    sorted.sort((a, b) => {
      const tierA = relationshipMap.value.get(entityIdOf(a))?.tier ?? 'unknown'
      const tierB = relationshipMap.value.get(entityIdOf(b))?.tier ?? 'unknown'
      return tierOrder[tierB]! - tierOrder[tierA]!
    })
  }
  return sorted
})

/** 只在聊天里出现过的人和群：关系列表已经整份读回，搜索与排序在这里做；选了标签时他们没有标签，不显示 */
const channelContacts = ref<Contact[]>([])

function sortedChannel(kind: 'person' | 'group') {
  if (selectedTags.value.length) return []
  const query = searchInput.value.trim().toLocaleLowerCase()
  // 名字和微信 ID 都能搜（与 D25 §3.1 的 keyword 一致）
  const list = channelContacts.value.filter(contact => (contact.kind ?? 'person') === kind && (!query
    || contact.name.toLocaleLowerCase().includes(query)
    || entityIdOf(contact).toLocaleLowerCase().includes(query)))
  const sorted = [...list]
  if (sortBy.value === 'name') sorted.sort((a, b) => a.name.localeCompare(b.name))
  else if (sortBy.value === 'name-desc') sorted.sort((a, b) => b.name.localeCompare(a.name))
  else if (sortBy.value === 'recent') sorted.sort((a, b) => (b.updatedAt || '').localeCompare(a.updatedAt || ''))
  else if (sortBy.value === 'tier') {
    sorted.sort((a, b) =>
      tierOrder[relationshipMap.value.get(b.id)?.tier ?? 'unknown']! - tierOrder[relationshipMap.value.get(a.id)?.tier ?? 'unknown']!)
  }
  return sorted
}

/** 联系人页群单独分组（D25 §1、任务书 G32）；空的分组不显示 */
const channelSections = computed(() => [
  {
    key: 'people',
    title: '聊天里认识的人',
    hint: '这些人来自聊天渠道或导入的数据，还没加进通讯录。名字取你在微信里的备注或对方昵称。',
    list: sortedChannel('person')
  },
  {
    key: 'groups',
    title: '群聊',
    hint: '她所在的、在白名单里或导入数据里出现过的群。',
    list: sortedChannel('group')
  }
].filter(section => section.list.length))

const totalPages = computed(() =>
  Math.max(1, Math.ceil(contactsStore.totalCount / contactsStore.pageSize))
)

/** StellaSearchInput 已做 300ms 防抖，这里收到的就是停止输入后的值 */
async function onSearchChange(value: string) {
  searchInput.value = value
  contactsStore.searchQuery = value.trim()
  contactsStore.currentPage = 1
  await contactsStore.fetchContacts()
  await loadRelationshipData()
}

function goToPage(page: number) {
  if (page < 1 || page > totalPages.value) return
  contactsStore.currentPage = page
  void contactsStore.fetchContacts().then(loadRelationshipData)
}

function toggleTag(tag: string) {
  const index = selectedTags.value.indexOf(tag)
  if (index > -1) selectedTags.value.splice(index, 1)
  else selectedTags.value.push(tag)
}

/** 关系投影按服务端 total/offset 连续读取，避免只拿第一批。 */
async function loadRelationshipData() {
  listAbort?.abort()
  const request = ++listGeneration
  const context = roleContextStore.context
  if (!context) return
  const abort = listAbort = new AbortController()
  projectionError.value = null
  const nextRelationship = new Map<string, RelationshipState>()
  const nextEmotion = new Map<string, EmotionState>()
  const nextChannel: Contact[] = []
  let offset = 0
  try {
    for (let page = 0; page < 20; page++) {
      const result = await contactsService.getRelationshipList(context.role_id, offset, abort.signal)
      if (request !== listGeneration || context.role_id !== roleContextStore.context?.role_id) return
      // 名录和这里同一份身份块，时间轴、认知页的名字跟着更新
      directory.absorb(result.contacts, true)
      for (const raw of result.contacts as Record<string, any>[]) {
        const identity = contactIdentityOf(raw)
        if (!identity) continue
        const id = identity.entity_id
        // D25 §3.1：in_address_book 为 false 的就是只在聊天里出现过的人和群
        // K38 之前的后端没有 in_address_book：沿用原来的判断（名字就是 ID 本身），K38 合入后删掉这一支
        const chatOnly = raw.in_address_book === false
          || (raw.in_address_book === undefined && raw.profile_available !== false && (raw.display_name ?? raw.nickname ?? id) === id)
        if (chatOnly) {
          nextChannel.push({
            id, entity_id: id, name: identity.display_name,
            display_name: identity.display_name,
            display_name_source: identity.display_name_source,
            kind: identity.kind,
            avatar: identity.avatar,
            createdAt: raw.updated_at ?? '', updatedAt: raw.updated_at ?? '', management_only: false
          })
        }
        if (raw.relationship_tier) {
          nextRelationship.set(id, {
            entity_id: id,
            tier: raw.relationship_tier,
            dimensions: raw.relationship_state ?? {},
            last_updated: raw.updated_at,
            evidence_count: raw.interaction_summary?.relationship_evidence_count ?? 0,
            derived_tier: raw.derived_relationship_tier ?? ''
          })
        }
        const emotion = raw.affect_state ?? raw.emotion_summary
        if (emotion) {
          nextEmotion.set(id, {
            entity_id: id,
            current_emotion: emotion,
            emotion_trend: 'stable',
            last_updated: raw.updated_at
          })
        }
      }
      offset += result.count
      if (!result.count || offset >= result.total) break
    }
    if (request !== listGeneration || context.role_id !== roleContextStore.context?.role_id) return
    relationshipMap.value = nextRelationship
    emotionMap.value = nextEmotion
    channelContacts.value = nextChannel
  } catch (failure) {
    if (request === listGeneration && !isCanceled(failure)) {
      // 关系投影失败不阻塞联系人目录，但必须报出来：清空映射会让界面看起来像
      // 「所有联系人都没有关系数据」，与 401/503/网络失败无法区分。
      relationshipMap.value = new Map()
      channelContacts.value = []
      emotionMap.value = new Map()
      projectionError.value = `关系与情绪投影读取失败：${failureText(failure)}`
    }
  }
}

function clearDetail() {
  detailGeneration++
  detailAbort?.abort()
  detailAbort = null
  currentRelationship.value = null
  currentEmotion.value = null
  currentEvidence.value = []
  evidenceTotal.value = 0
  evidenceOffset.value = 0
  evidenceLoading.value = false
  evidenceError.value = null
  detailLoading.value = false
  detailError.value = null
}

/**
 * 结算一个只读维度：404 视为「尚无该维度记录」的正常空态，其余失败原样报出。
 * 取消照常抛出，交由调用方的代次守卫与 isCanceled 判定处理。
 */
async function settleDimension<T>(label: string, run: () => Promise<T>): Promise<{ value: T | null; error: string | null }> {
  try {
    return { value: await run(), error: null }
  } catch (failure) {
    if (isCanceled(failure)) throw failure
    if (requestFailure(failure).status === 404) return { value: null, error: null }
    return { value: null, error: `${label}读取失败：${failureText(failure)}` }
  }
}

async function loadDetailData() {
  if (!selectedContact.value) return
  clearDetail()
  const context = roleContextStore.context
  if (!context) return
  const request = detailGeneration
  const abort = detailAbort = new AbortController()
  const entityId = entityIdOf(selectedContact.value)
  detailLoading.value = true
  try {
    // 404 是「该联系人尚无此维度记录」，是正常空态；其余状态（401/503/网络）是真实失败，
    // 必须报出来，不能当成空数据。两个维度各自独立结算，一个失败不掩盖另一个的成功。
    const [relationship, emotion] = await Promise.all([
      settleDimension('关系状态', () => contactsService.getRelationship(entityId, context.role_id, abort.signal)),
      settleDimension('情绪状态', () => contactsService.getEmotion(entityId, context.role_id, abort.signal))
    ])
    if (request !== detailGeneration) return
    currentRelationship.value = relationship.value
    currentEmotion.value = emotion.value
    const failures = [relationship.error, emotion.error].filter((text): text is string => !!text)
    if (failures.length) detailError.value = failures.join('；')
    await loadEvidenceMore()
  } catch (failure) {
    if (request === detailGeneration && !isCanceled(failure)) detailError.value = failureText(failure)
  } finally {
    if (request === detailGeneration) detailLoading.value = false
  }
}

async function loadEvidenceMore() {
  const contact = selectedContact.value
  const context = roleContextStore.context
  if (!contact || !context || evidenceLoading.value) return
  if (evidenceOffset.value > 0 && evidenceOffset.value >= evidenceTotal.value) return
  const request = detailGeneration
  const abort = detailAbort ?? (detailAbort = new AbortController())
  evidenceLoading.value = true
  evidenceError.value = null
  try {
    const page = await contactsService.getRelationshipEvidence(
      entityIdOf(contact), context.role_id, evidenceOffset.value, abort.signal
    )
    if (request !== detailGeneration) return
    const seen = new Set(currentEvidence.value.map(evidenceDedupeKey))
    for (const item of page.evidence) {
      const key = evidenceDedupeKey(item)
      if (seen.has(key)) continue
      seen.add(key)
      currentEvidence.value.push(item)
    }
    evidenceTotal.value = page.total
    evidenceOffset.value = page.offset + page.count
    if (page.count === 0 && evidenceOffset.value < page.total) {
      evidenceError.value = '证据分页未前进，请重试。'
    }
  } catch (failure) {
    if (request === detailGeneration && !isCanceled(failure)) evidenceError.value = failureText(failure)
  } finally {
    if (request === detailGeneration) evidenceLoading.value = false
  }
}

const getContactTier = (contact: Contact) =>
  relationshipMap.value.get(entityIdOf(contact))?.tier

const getContactEmotion = (contact: Contact) =>
  emotionMap.value.get(entityIdOf(contact))

const getContactLastUpdated = (contact: Contact) =>
  relationshipMap.value.get(entityIdOf(contact))?.last_updated

function openAddDialog() {
  editingContact.value = null
  formData.value = { name: '', tags: [], description: '', entity_id: '' }
  dialogVisible.value = true
}

function openEditDialog(contact: Contact) {
  editingContact.value = contact
  formData.value = {
    name: contact.name,
    tags: contact.tags ?? [],
    description: contact.description ?? '',
    entity_id: entityIdOf(contact)
  }
  dialogVisible.value = true
}

/** 「出现过的群」点一下：换成那个群的详情；群不在列表里时用名录里的身份块拼一个只读条目 */
function openGroup(group: ContactGroupRef) {
  const known = channelContacts.value.find(contact => entityIdOf(contact) === group.entity_id)
  const identity = directory.identity(group.entity_id)
  openDetailDialog(known ?? {
    id: group.entity_id, entity_id: group.entity_id, name: group.display_name,
    display_name: group.display_name, display_name_source: group.display_name_source,
    kind: 'group', avatar: identity?.avatar ?? null,
    createdAt: '', updatedAt: '', management_only: false
  })
}

function openDetailDialog(contact: Contact) {
  techOpen.value = []
  selectedContact.value = contact
  clearDetail()
  detailDialogVisible.value = true
  // 原先挂在 el-dialog 的 @open 上；StellaModal 不转发 open，打开时直接加载
  void loadDetailData()
}

async function saveContact() {
  if (!formData.value.name.trim()) {
    feedback.warning('请填写联系人名称')
    return
  }
  const payload = {
    name: formData.value.name.trim(),
    entity_id: formData.value.entity_id?.trim() || undefined,
    tags: formData.value.tags,
    description: formData.value.description
  }
  try {
    if (editingContact.value) {
      await contactsStore.updateContact(editingContact.value.id, payload)
      feedback.success('联系人已更新')
    } else {
      await contactsStore.addContact(payload)
      feedback.success('联系人已创建')
    }
    dialogVisible.value = false
    await loadRelationshipData()
  } catch {
    feedback.error(contactsStore.error ?? '保存联系人失败')
  }
}

function confirmDelete(contact: Contact) {
  contactToDelete.value = contact
  deleteDialogVisible.value = true
}

async function removeContact() {
  if (!contactToDelete.value) return
  try {
    await contactsStore.deleteContact(contactToDelete.value.id)
    feedback.success('联系人已删除')
    deleteDialogVisible.value = false
    contactToDelete.value = null
    await loadRelationshipData()
  } catch {
    feedback.error(contactsStore.error ?? '删除联系人失败')
  }
}

const formatDate = (date: string | undefined) => {
  if (!date) return '—'
  const parsed = new Date(date)
  return Number.isNaN(parsed.getTime()) ? date : formatProjectDateTime(parsed, { hour12: false })
}

const formatRelativeDate = (date: string | undefined) => {
  if (!date) return ''
  const days = Math.floor((Date.now() - new Date(date).getTime()) / 86_400_000)
  if (days <= 0) return '今天'
  if (days === 1) return '昨天'
  if (days < 7) return `${days} 天前`
  if (days < 30) return `${Math.floor(days / 7)} 周前`
  return formatDate(date)
}

const formatTier = (tier?: string) =>
  ({ close: '密友', familiar: '熟人', casual: '泛泛', stranger: '陌生', unknown: '未知' } as Record<string, string>)[tier ?? ''] ?? '未知'

const formatEmotion = (emotion?: EmotionState) => {
  if (!emotion?.current_emotion) return ''
  const score = (emotion.current_emotion.joy ?? 0) - (emotion.current_emotion.sadness ?? 0)
  if (score > 0.5) return '情绪：愉快'
  if (score > 0) return '情绪：平和'
  if (score > -0.5) return '情绪：中性'
  return '情绪：低落'
}

const formatEmotionTrend = (trend?: string) =>
  ({ improving: '改善', stable: '稳定', declining: '下降' } as Record<string, string>)[trend ?? ''] ?? trend ?? ''

const formatDimensionKey = (key: string) =>
  ({ trust: '信任', affection: '亲密', attachment: '依恋', romantic_attraction: '浪漫吸引', tension: '紧张' } as Record<string, string>)[key] ?? key

const formatEmotionKey = (key: string) =>
  ({ joy: '喜悦', sadness: '悲伤', fear: '恐惧', anger: '愤怒', trust: '信任', anticipation: '期待', arousal: '兴奋' } as Record<string, string>)[key] ?? key

watch(
  () => roleContextStore.context,
  (next, previous) => {
    if (next?.role_id === previous?.role_id) return
    clearDetail()
    relationshipMap.value = new Map()
    channelContacts.value = []
    emotionMap.value = new Map()
    selectedContact.value = null
    detailDialogVisible.value = false
    searchInput.value = ''
    contactsStore.searchQuery = ''
    if (next) {
      void contactsStore.fetchContacts().then(loadRelationshipData)
    }
  }
)

// 事件流（N8 §6）：有新消息或新记忆时重读联系人与关系投影；打开着的详情不动
useLiveRefresh({
  social: () => {
    if (roleContextStore.hasContext) void contactsStore.fetchContacts().then(loadRelationshipData)
  }
})

onMounted(async () => {
  if (!roleContextStore.hasContext) return
  await contactsStore.fetchContacts()
  await loadRelationshipData()
})

onBeforeUnmount(() => {
  listAbort?.abort()

  detailAbort?.abort()
})
</script>

<style scoped>
.contacts-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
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
}

.scope-gate code,
.filter-note code {
  font-family: var(--font-family-mono);
  color: var(--color-primary-cyan);
}

.contacts-header {
  display: flex;
  gap: var(--spacing-md);
  align-items: center;
}

.search-bar {
  flex: 1;
}

.filters-row {
  display: flex;
  gap: var(--spacing-xl);
  align-items: center;
  flex-wrap: wrap;
}

.filter-group {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.filter-label {
  color: var(--color-text-secondary);
  font-weight: var(--font-weight-medium);
  font-size: var(--font-size-small);
}

.filter-hint {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.filter-note {
  flex: 1;
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.filter-select {
  width: 160px;
}

.tags-filter {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

/* ElButton 相邻兄弟自带 margin-left，换行排布时用 gap 统一 */
.tags-filter :deep(.el-button + .el-button),
.contact-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.state-retry {
  margin-top: calc(var(--spacing-sm) * -1);
}

.state-note {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-2xl);
  text-align: center;
  color: var(--color-text-secondary);
}

.state-note p {
  margin: 0;
}

.state-error {
  color: var(--color-error);
}

.empty-state {
  padding: var(--spacing-3xl) var(--spacing-lg);
}

.closure-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.group-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.group-list li {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.group-seen,
.section-empty-note {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.channel-contacts {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin-top: var(--spacing-lg);
}

.channel-contacts__title {
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.channel-contacts__hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.contact-name.contact-name--masked {
  font-weight: var(--font-weight-regular);
  color: var(--color-text-tertiary);
}

.contacts-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.contact-card {
  display: flex;
  gap: var(--spacing-md);
  align-items: flex-start;
}

.contact-info {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.contact-header-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

.contact-name {
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
}

.contact-desc {
  margin: 0;
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
}

.contact-meta {
  display: flex;
  gap: var(--spacing-lg);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.contact-tags {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
}

.contact-actions {
  display: flex;
  gap: var(--spacing-sm);
  align-items: center;
}

.pagination {
  display: flex;
  justify-content: center;
  margin-top: var(--spacing-lg);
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

.delete-confirm {
  margin: 0;
  color: var(--color-text-secondary);
}

.detail-content {
  padding: 0;
}

.detail-header {
  display: flex;
  align-items: center;
  gap: var(--spacing-lg);
  margin-bottom: var(--spacing-xl);
  padding-bottom: var(--spacing-lg);
  border-bottom: 1px solid var(--color-border-light);
}

.detail-title-area {
  flex: 1;
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.detail-title-area h3 {
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-title);
}

.detail-sections {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xl);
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
  border-bottom: 1px solid var(--color-border-light);
}

.section-count {
  margin-left: var(--spacing-sm);
  font-size: var(--font-size-small);
  font-weight: var(--font-weight-regular);
  color: var(--color-text-tertiary);
}

.detail-field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.detail-field .label {
  color: var(--color-text-secondary);
  font-weight: var(--font-weight-medium);
  font-size: var(--font-size-small);
}

.detail-field .value {
  color: var(--color-text-primary);
  font-size: var(--font-size-body);
}

.detail-field .value.mono {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  overflow-wrap: anywhere;
}

.detail-field .notes {
  margin: 0;
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
}

.tags-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
}

.tier-value {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.tier-value.tier-close { color: var(--color-success); }
.tier-value.tier-familiar { color: var(--color-info); }
.tier-value.tier-casual { color: var(--color-warning); }

.tier-desc {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.dimensions-grid,
.emotions-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: var(--spacing-sm);
}

.dimension-item,
.emotion-item {
  padding: var(--spacing-xs) var(--spacing-sm);
  background: var(--color-bg-tertiary);
  border-radius: var(--radius-sm);
  font-size: var(--font-size-small);
  color: var(--color-text-primary);
}

.trend-value.trend-improving { color: var(--color-success); }
.trend-value.trend-stable { color: var(--color-text-secondary); }
.trend-value.trend-declining { color: var(--color-error); }

.evidence-timeline {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  padding-left: var(--spacing-sm);
}

.evidence-item {
  display: flex;
  gap: var(--spacing-md);
  position: relative;
  padding-left: var(--spacing-md);
  border-left: 1px solid var(--color-border-light);
}

/* 层级色只给 StellaBadge（DESIGN.md），时间线圆点改用强调青 */
.evidence-dot {
  position: absolute;
  left: calc(var(--spacing-xs) * -1);
  top: var(--spacing-sm);
  width: var(--spacing-sm);
  height: var(--spacing-sm);
  border-radius: var(--radius-full);
  background: var(--color-primary-cyan);
}

.evidence-time {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.evidence-type {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.evidence-summary {
  margin-top: var(--spacing-xs);
  color: var(--color-text-primary);
  line-height: var(--line-height-normal);
}

.evidence-meta {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  margin-top: var(--spacing-xs);
}
</style>
