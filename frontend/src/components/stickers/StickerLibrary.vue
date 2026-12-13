<template>
  <div class="sticker-library">
    <div class="sticker-library__head">
      <div>
        <h3 class="sticker-library__title">{{ roleName }}的表情包</h3>
        <p class="sticker-library__sub">{{ countsText }}</p>
      </div>
      <StellaButton :variant="primaryImport ? 'primary' : 'secondary'" :icon="Upload" :disabled="!library && loading" @click="importOpen = true">导入表情包</StellaButton>
    </div>

    <!-- 能力说明（G17）：供应商不能看图、微信版本没实测过 -->
    <StellaAlert v-if="taggingWarning" type="info" :title="taggingWarning" description="表情照常入库，进「待打标签」，可以在下面一张张补上情绪和场景。" />
    <StellaAlert v-if="sendWarning" type="warning" :title="sendWarning.title" :description="sendWarning.description" />

    <div v-if="library && library.counts.total" class="sticker-library__toolbar">
      <StellaSegmented v-model="sort" :options="SORT_OPTIONS" size="sm" ariaLabel="表情排序" />
      <StellaSelect v-model="emotion" :options="EMOTION_OPTIONS" clearable size="sm" placeholder="全部情绪" aria-label="按情绪筛选" />
      <StellaSelect v-model="scene" :options="SCENE_OPTIONS" clearable size="sm" placeholder="全部场景" aria-label="按场景筛选" />
      <StellaSelect v-model="sendMode" :options="sendModeOptions" clearable size="sm" placeholder="能否发送：全部" aria-label="按能否发送筛选" />
      <StellaSelect v-model="enabledFilter" :options="ENABLED_OPTIONS" clearable size="sm" placeholder="启用状态：全部" aria-label="按启用状态筛选" />
      <!-- Q11：伴侣现画的单独筛出来，方便集中删掉不满意的 -->
      <StellaSelect v-model="triggerFilter" :options="TRIGGER_OPTIONS" clearable size="sm" placeholder="来源：全部" aria-label="按来源筛选" />
    </div>

    <!-- v1.2 G35：多选、批量删除、一键打标签 -->
    <div v-if="library && library.counts.total" class="sticker-library__batch" :class="{ 'is-selecting': selecting }">
      <template v-if="!selecting">
        <StellaButton size="sm" :disabled="deleting" @click="startSelecting">多选</StellaButton>
        <StellaButton v-if="retagRunning && !retagOpen" size="sm" variant="assist" @click="openRetag(null, retagCount)">查看打标签进度</StellaButton>
        <StellaButton
          v-else-if="library.counts.untagged"
          size="sm"
          variant="assist"
          :disabled="Boolean(retagBlocked) || retagRunning"
          @click="openRetag({ untagged: true }, untaggedBatch)"
        >给全部待打标签的打标签（{{ untaggedBatch }} 张）</StellaButton>
      </template>
      <template v-else>
        <span class="sticker-library__selected" role="status" aria-live="polite">已选 {{ selected.length }} 张</span>
        <StellaButton size="sm" variant="ghost" :disabled="!library.items.length || deleting" @click="toggleAll">
          {{ allSelected ? '取消全选' : `全选当前筛选结果（${library.items.length} 张）` }}
        </StellaButton>
        <span class="sticker-library__spacer" />
        <StellaButton
          size="sm"
          variant="assist"
          :disabled="!selected.length || selected.length > BATCH_LIMIT || Boolean(retagBlocked) || retagRunning || deleting"
          @click="openRetag({ slugs: [...selected] }, selected.length)"
        >一键打标签{{ selected.length ? `（${selected.length} 张）` : '' }}</StellaButton>
        <StellaButton size="sm" variant="danger" :disabled="!selected.length || retagRunning" :loading="deleting" @click="removeSelected">
          删除{{ selected.length ? `（${selected.length} 张）` : '' }}
        </StellaButton>
        <StellaButton size="sm" variant="ghost" :disabled="deleting" @click="stopSelecting">完成</StellaButton>
      </template>
    </div>
    <p v-if="library && !selecting && !retagBlocked && library.counts.untagged > BATCH_LIMIT" class="sticker-library__reason">
      一次最多打 {{ BATCH_LIMIT }} 张，打完再点一次接着打剩下的。
    </p>
    <p v-if="library && retagBlocked && (selecting || library.counts.untagged)" class="sticker-library__reason">{{ retagBlocked }}</p>
    <p v-if="library && selecting && selected.length > BATCH_LIMIT && !retagBlocked" class="sticker-library__reason">
      一键打标签一次最多 {{ BATCH_LIMIT }} 张，现在选了 {{ selected.length }} 张；删除不受这个限制，会自动分批。
    </p>
    <p v-if="library && retagRunning && selecting" class="sticker-library__reason">正在打标签，结束前不能删除，也不能再开一批。</p>
    <StellaInlineError v-if="batchError" :error="batchError" />

    <StellaSkeleton v-if="loading && !library" :rows="4" />
    <StellaInlineError v-else-if="error && !library" :error="error" :retry="load" />
    <template v-else-if="library">
      <StellaInlineError v-if="error" :error="error" :retry="load" />
      <StellaEmpty
        v-if="!library.counts.total"
        illustration="role"
        title="还没有表情包"
        :description="`把表情图片拖进来，自动识别格式、打标签。表情只属于${roleName}；没有表情时她只发文字。`"
      />
      <StellaEmpty v-else-if="!library.items.length" size="sm" illustration="search" title="没有符合筛选的表情" description="换个筛选条件，或者清空筛选。" />
      <ul v-else class="sticker-library__wall" :aria-busy="loading || undefined" aria-label="表情墙">
        <li v-for="item in library.items" :key="item.slug">
          <StellaTooltip :content="sendModeText(item)" :disabled="selecting">
            <!-- 多选时整张卡片点一下就勾选/取消；键盘焦点只落在角上的多选框，避免一张卡两个焦点 -->
            <div
              class="sticker-card"
              :class="{
                'is-off': !item.enabled || item.send_mode === 'collect_only' || item.send_mode === 'image_disabled',
                'is-selecting': selecting,
                'is-selected': selecting && isSelected(item.slug)
              }"
              :role="selecting ? undefined : 'button'"
              :tabindex="selecting ? undefined : 0"
              :aria-label="selecting ? undefined : `编辑「${item.name}」，${sendModeText(item)}`"
              @click="onCardClick(item)"
              @keydown.enter.prevent="!selecting && (editing = item)"
              @keydown.space.prevent="!selecting && (editing = item)"
            >
              <div class="sticker-card__thumb">
                <span v-if="selecting" class="sticker-card__check" @click.stop>
                  <StellaCheckbox
                    :model-value="isSelected(item.slug)"
                    :aria-label="`选择「${item.name}」`"
                    :disabled="deleting"
                    @update:model-value="toggle(item.slug)"
                  />
                </span>
                <StickerThumb :role-id="roleId" :slug="item.slug" :animated="item.animated" :alt="item.name" />
                <StellaBadge v-if="item.source === 'ai_drawn'" class="sticker-card__ai" status="warning" text="AI 画的" />
              </div>
              <span class="sticker-card__name" :title="item.name">{{ item.name }}</span>
              <span class="sticker-card__labels">
                <StellaBadge v-if="badgeOf(item)" :status="badgeOf(item)!.status" :text="badgeOf(item)!.text" />
                <span v-else class="sticker-card__emotions">{{ emotionText(item) }}</span>
              </span>
            </div>
          </StellaTooltip>
        </li>
      </ul>
    </template>

    <StickerImportDialog
      v-model:visible="importOpen"
      :role-id="roleId"
      :role-name="roleName"
      :tagging="library?.tagging_capability ?? null"
      :auto-tag-default="library?.import_preferences.auto_tag ?? true"
      @changed="load"
    />
    <StickerBatchRetagDialog
      v-model:visible="retagOpen"
      :role-id="roleId"
      :target="retagTarget"
      :count="retagCount"
      :tagging="library?.tagging_capability ?? null"
      @running="value => (retagRunning = value)"
      @changed="load"
    />
    <StickerEditDrawer
      :role-id="roleId"
      :sticker="editing"
      :tagging="library?.tagging_capability ?? null"
      @close="editing = null"
      @saved="onSaved"
      @removed="onRemoved"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Upload } from '@element-plus/icons-vue'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCheckbox,
  StellaEmpty,
  StellaInlineError,
  StellaSegmented,
  StellaSelect,
  StellaSkeleton,
  StellaTooltip,
  feedback
} from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  BATCH_LIMIT,
  EMOTION_LABELS,
  SCENE_LABELS,
  SEND_MODE_LABELS,
  sendModeText,
  STICKER_EMOTIONS,
  STICKER_SCENES,
  stickersService,
  type BatchRetagTarget,
  type Sticker,
  type StickerEmotion,
  type StickerLibrary,
  type StickerScene,
  type StickerSendMode,
  type StickerSort
} from '@/api/stickers'
import StickerBatchRetagDialog from './StickerBatchRetagDialog.vue'
import StickerEditDrawer from './StickerEditDrawer.vue'
import StickerImportDialog from './StickerImportDialog.vue'
import StickerThumb from './StickerThumb.vue'

/**
 * 表情库（G17，N11；交互稿 docs/design/v1.1.3-wireframes/）。角色工坊「表情包」Tab 与新建向导第 3 步共用。
 * - 表情只属于这个角色（§2.2 第 9 条），所有读写都带 roleId
 * - 表情墙默认最近导入在前，可切「最近发过」；「待打标签」不置顶，用「能否发送」筛选找（§2.2 第 2 条）
 * - 筛选和排序都交给后端（GET 的查询参数），前端不自己过滤
 */
const props = withDefaults(defineProps<{ roleId: string; roleName: string; primaryImport?: boolean }>(), { primaryImport: false })
const emit = defineEmits<{ counts: [total: number] }>()

const SORT_OPTIONS = [
  { value: 'imported', label: '最近导入' },
  { value: 'last_sent', label: '最近发过' }
]
const EMOTION_OPTIONS = STICKER_EMOTIONS.map(value => ({ value, label: EMOTION_LABELS[value] }))
const SCENE_OPTIONS = STICKER_SCENES.map(value => ({ value, label: SCENE_LABELS[value] }))
const TRIGGER_OPTIONS = [{ value: 'companion', label: '伴侣现画' }]
const ENABLED_OPTIONS = [
  { value: 'on', label: '已启用' },
  { value: 'off', label: '已停用' }
]
const SEND_MODES: StickerSendMode[] = ['sticker', 'image', 'image_disabled', 'untagged', 'collect_only']

const library = ref<StickerLibrary | null>(null)
const loading = ref(false)
const error = ref<RequestFailure | null>(null)
const sort = ref<StickerSort>('imported')
const emotion = ref<StickerEmotion | null>(null)
const scene = ref<StickerScene | null>(null)
const sendMode = ref<StickerSendMode | null>(null)
const enabledFilter = ref<'on' | 'off' | null>(null)
const triggerFilter = ref<'companion' | null>(null)
const importOpen = ref(false)
const editing = ref<Sticker | null>(null)
/** G35 多选：选中的 slug，按点选顺序 */
const selecting = ref(false)
const selected = ref<string[]>([])
const deleting = ref(false)
const batchError = ref<RequestFailure | null>(null)
const retagOpen = ref(false)
const retagTarget = ref<BatchRetagTarget | null>(null)
const retagCount = ref(0)
const retagRunning = ref(false)
let controller: AbortController | null = null

const sendModeOptions = computed(() => SEND_MODES.map(value => {
  const count = library.value?.counts[value]
  return { value, label: `${SEND_MODE_LABELS[value]}${typeof count === 'number' ? `（${count}）` : ''}` }
}))

const countsText = computed(() => {
  const counts = library.value?.counts
  if (!counts) return '表情只属于这个伴侣，切换伴侣时表情库跟着换。'
  if (!counts.total) return '还没有表情。表情只属于这个伴侣，切换伴侣时表情库跟着换。'
  const sendable = counts.sticker + counts.image
  const parts = [`共 ${counts.total} 张，${sendable} 张能发`]
  if (counts.image) parts.push(`其中 ${counts.image} 张静态图以图片发出`)
  if (counts.untagged) parts.push(`${counts.untagged} 张待打标签`)
  if (counts.collect_only) parts.push(`${counts.collect_only} 张只能收藏`)
  return parts.join('，')
})

const taggingWarning = computed(() => {
  const capability = library.value?.tagging_capability
  if (!capability) return ''
  if (!capability.provider_id) return '现在没有使用中的供应商，导入后需要手动打标签'
  if (capability.image_input === 'unsupported') return `「${capability.provider_name ?? capability.provider_id}」不能看图，导入后需要手动打标签`
  return ''
})

const sendWarning = computed(() => {
  const capability = library.value?.send_capability
  if (!capability || !library.value?.counts.total) return null
  if (capability.status === 'no_channel') {
    return { title: '微信渠道没有在运行，表情暂时发不出去', description: '表情会留在库里。连上微信后，伴侣回复和主动消息里就会用到。' }
  }
  if (capability.status === 'unverified') {
    const version = capability.client_version ? `当前微信版本 ${capability.client_version}` : '当前微信版本'
    return { title: `${version}未经实测，表情可能发不出去`, description: '发不出去时她只发文字，不会重试。静态图以图片发出的方式也还没在真实微信上验收过。' }
  }
  return null
})

/** 供应商不能看图时一键打标签禁用并说明原因（G35 第 4 条）；unknown 时照常允许，失败会在结果里按原因列出 */
const retagBlocked = computed(() => {
  const capability = library.value?.tagging_capability
  if (!capability) return ''
  if (!capability.provider_id) return '现在没有使用中的供应商，不能一键打标签。到供应商中心设一个能看图的供应商后再试。'
  if (capability.image_input === 'unsupported') {
    return `「${capability.provider_name ?? capability.provider_id}」不能看图，不能一键打标签。换一个能看图的供应商，或者点开表情手动选情绪和场景。`
  }
  return ''
})

/** K46：`{untagged: true}` 一次最多取 200 张 */
const untaggedBatch = computed(() => Math.min(library.value?.counts.untagged ?? 0, BATCH_LIMIT))

const allSelected = computed(() => {
  const items = library.value?.items ?? []
  return items.length > 0 && items.every(item => selected.value.includes(item.slug))
})

const isSelected = (slug: string) => selected.value.includes(slug)

function toggle(slug: string) {
  selected.value = isSelected(slug) ? selected.value.filter(value => value !== slug) : [...selected.value, slug]
}

function onCardClick(item: Sticker) {
  if (selecting.value) {
    if (!deleting.value) toggle(item.slug)
  } else editing.value = item
}

function toggleAll() {
  const slugs = (library.value?.items ?? []).map(item => item.slug)
  selected.value = allSelected.value ? selected.value.filter(slug => !slugs.includes(slug)) : [...new Set([...selected.value, ...slugs])]
}

function startSelecting() {
  selecting.value = true
  selected.value = []
  batchError.value = null
}

function stopSelecting() {
  selecting.value = false
  selected.value = []
  batchError.value = null
}

function openRetag(target: BatchRetagTarget | null, count: number) {
  retagTarget.value = target
  retagCount.value = count
  batchError.value = null
  retagOpen.value = true
}

/** 批量删除：二次确认写明张数和不能撤销；后端一次最多 200 张，超过就分批顺序发 */
async function removeSelected() {
  const slugs = [...selected.value]
  if (!slugs.length) return
  const ok = await feedback.confirm({
    title: `删除 ${slugs.length} 张表情？`,
    message: `会删除 ${slugs.length} 张表情的文件，不能撤销。以后再导入同一张图，发送统计会接着算。`,
    confirmText: `删除 ${slugs.length} 张`,
    danger: true
  })
  if (!ok) return
  deleting.value = true
  batchError.value = null
  let deleted = 0
  let missing = 0
  try {
    for (let start = 0; start < slugs.length; start += BATCH_LIMIT) {
      const result = await stickersService.batchDelete(props.roleId, slugs.slice(start, start + BATCH_LIMIT))
      deleted += result.deleted.length
      missing += result.missing.length
    }
    selected.value = []
    feedback.success(missing ? `已删除 ${deleted} 张，另有 ${missing} 张已经不在库里` : `已删除 ${deleted} 张`)
  } catch (error) {
    batchError.value = requestFailure(error)
    // 分批时前面的批次可能已经删掉了，留着的选中项按刷新后的列表收拢
  } finally {
    deleting.value = false
    void load()
  }
}

function emotionText(item: Sticker) {
  const labels = [...item.emotions.map(value => EMOTION_LABELS[value] ?? value), ...item.scenes.map(value => SCENE_LABELS[value] ?? value)]
  return labels.length ? labels.join(' · ') : '—'
}

function badgeOf(item: Sticker): { status: 'warning' | 'error' | 'info'; text: string } | null {
  if (!item.enabled) return { status: 'info', text: '已停用' }
  if (item.blocked_by_policy) return { status: 'error', text: '被拦截词挡住' }
  if (item.send_mode === 'untagged') return { status: 'warning', text: '待打标签' }
  if (item.send_mode === 'collect_only') return { status: 'warning', text: '只能收藏' }
  if (item.send_mode === 'image_disabled') return { status: 'info', text: '不以图片发出' }
  return null
}

async function load() {
  controller?.abort()
  controller = new AbortController()
  loading.value = true
  try {
    library.value = await stickersService.list(props.roleId, {
      sort: sort.value,
      emotion: emotion.value,
      scene: scene.value,
      send_mode: sendMode.value,
      enabled: enabledFilter.value === null ? null : enabledFilter.value === 'on',
      trigger: triggerFilter.value
    }, controller.signal)
    error.value = null
    emit('counts', library.value.counts.total)
    // 选中项只保留当前筛选结果里还在的：换了筛选或删掉以后，看不见的不会被一起删或打标签
    const visible = new Set(library.value.items.map(item => item.slug))
    selected.value = selected.value.filter(slug => visible.has(slug))
  } catch (caught) {
    if (isCanceled(caught)) return
    error.value = requestFailure(caught)
  } finally {
    loading.value = false
  }
}

function onSaved() {
  editing.value = null
  void load()
}

function onRemoved() {
  editing.value = null
  void load()
}

watch([() => props.roleId, sort, emotion, scene, sendMode, enabledFilter, triggerFilter], load, { immediate: true })
// 切换角色：筛选和正在编辑的那张都清掉
watch(() => props.roleId, () => {
  editing.value = null
  library.value = null
  stopSelecting()
})

onBeforeUnmount(() => controller?.abort())

defineExpose({ reload: load })
</script>

<style scoped>
.sticker-library {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.sticker-library__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.sticker-library__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.sticker-library__sub {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.sticker-library__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.sticker-library__batch {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.sticker-library__batch.is-selecting {
  padding: var(--spacing-sm) var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-secondary);
}

.sticker-library__selected {
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
  font-variant-numeric: tabular-nums;
}

.sticker-library__spacer {
  flex: 1;
}

.sticker-library__reason {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.sticker-library__toolbar > .stella-select {
  width: 160px;
}

.sticker-library__wall {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(128px, 1fr));
  gap: var(--spacing-md);
  margin: 0;
  padding: 0;
  list-style: none;
}

.sticker-card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding: var(--spacing-sm);
  border: 1px solid var(--card-line);
  border-radius: var(--radius-lg);
  background: var(--color-bg-primary);
  cursor: pointer;
  transition: border-color var(--transition-normal) var(--easing-ease-out);
}

.sticker-card:hover {
  border-color: var(--color-primary-cyan);
}

.sticker-card:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.sticker-card.is-selected {
  border-color: var(--color-primary-purple);
  background: var(--color-bg-hover);
}

.sticker-card__check {
  position: absolute;
  top: var(--spacing-xs);
  left: var(--spacing-xs);
  z-index: 1;
  display: inline-flex;
  padding: 0 var(--spacing-xs);
  border-radius: var(--radius-sm);
  background: var(--color-bg-primary);
}

.sticker-card.is-off :deep(.sticker-thumb) {
  opacity: 0.55;
}

.sticker-card__thumb {
  position: relative;
}

.sticker-card__ai {
  position: absolute;
  top: var(--spacing-xs);
  right: var(--spacing-xs);
}

.sticker-card__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-primary);
  font-weight: var(--font-weight-medium);
}

.sticker-card__labels {
  min-height: 24px;
}

.sticker-card__emotions {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}
</style>
