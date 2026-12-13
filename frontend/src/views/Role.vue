<template>
  <div class="companion-overview">
    <!-- G27：微信发送暂停时在主页顶部提示，可以就地「继续发送」 -->
    <SendPausedBanner class="send-paused-banner" show-channel-link />
    <div class="overview-layout">
      <!-- 左侧：立绘展示区 -->
      <div class="portrait-section">
        <div class="portrait-container">
          <img
            v-if="portraitUrl && !portraitFailed"
            :src="portraitUrl"
            :alt="companionName"
            class="portrait-image"
            loading="lazy"
            @error="portraitFailed = true"
          />
          <div v-else class="portrait-placeholder">
            <span class="placeholder-hint">立绘待配置</span>
          </div>
        </div>
        <div class="companion-basic-info">
          <h2 class="companion-display-name">{{ companionName }}</h2>
          <p class="companion-intro">
            {{ currentRoleId ? registryRole?.description ?? '' : '还没有选择查看的角色，请在顶栏「当前伴侣」里选择。' }}
          </p>
        </div>
      </div>

      <!-- 右侧：她自己的一天 -->
      <div class="status-section">
        <!-- 此刻 + 今天：同一份 world-state -->
        <StellaGlassCard v-if="worldLoading && !world" padding="md" aria-live="polite">
          <div class="card-loading">
            <StellaSpinner show-label label="正在看看她在做什么…" />
          </div>
        </StellaGlassCard>
        <StellaGlassCard v-else-if="worldMissing" padding="md" title="此刻">
          <p class="card-empty">这个角色还没有自己的小世界。</p>
        </StellaGlassCard>
        <StellaGlassCard v-else-if="worldError" padding="md" title="此刻" role="alert">
          <p class="error-message">{{ worldError }}</p>
          <StellaButton size="sm" @click="loadWorld()">重试</StellaButton>
        </StellaGlassCard>
        <template v-else-if="world">
          <StellaGlassCard padding="md" class="now-card" aria-labelledby="now-title">
            <template #header><h3 id="now-title" class="card-title">此刻</h3></template>
            <p class="now-where">
              {{ slotLabel(world.slot) }}<template v-if="world.current_entry?.place_name"> · 在{{ world.current_entry.place_name }}</template>
            </p>
            <!-- 没有活动时只陈述事实，不替她编造在做什么 -->
            <!-- D9：当前时段没有自己的条目，是更早开始的活动还在继续 -->
            <p v-if="world.current_entry?.continues_from" class="now-continues">从{{ slotLabel(world.current_entry.continues_from) }}开始，还在继续</p>
            <p v-if="world.current_entry" class="now-doing">{{ world.current_entry.material }}</p>
            <p v-else class="now-doing quiet">{{ currentRestricted ? (world.restricted_label || '有固定安排') : '没什么特别的事' }}</p>
            <!-- physics_facts 是给模型的世界约束（防 OOC），不是氛围描述，不在界面展示 -->
            <p class="now-ambient">
              {{ seasonLabel(world.season) }} · {{ weatherLabel(world.weather) }} · {{ dayKindLabel(world.day_kind) }}
            </p>
          </StellaGlassCard>

          <StellaGlassCard padding="md" aria-labelledby="today-title">
            <template #header><h3 id="today-title" class="card-title">今天</h3></template>
            <ScheduleRegenerate :world="world" @changed="loadWorld(true)" />
            <!-- 只列到当前时段：DayPlan 一早就抽好了全天，未来时段的内容不提前摆出来 -->
            <ol class="schedule">
              <li
                v-for="row in schedule"
                :key="row.key"
                class="schedule-row"
                :class="{ current: row.current, past: row.past }"
                :aria-current="row.current ? 'time' : undefined"
              >
                <span class="schedule-slot">{{ row.label }}</span>
                <span class="schedule-body">
                  <template v-if="row.entries.length">
                    <span v-for="entry in row.entries" :key="entry.entry_id" class="schedule-entry">
                      {{ entry.material }}
                    </span>
                  </template>
                  <!-- D9：被更早开始的跨时段活动覆盖，不说「没什么特别的事」 -->
                  <span v-else-if="row.continuation" class="schedule-entry schedule-continues">
                    <span class="schedule-continues-label">还在继续（{{ slotLabel(row.continuation.from) }}开始）</span>{{ row.continuation.entry.material }}
                  </span>
                  <!-- 被日子类型占用的时段（如上学日白天）说明去向；其余空时段就是没安排，不编造 -->
                  <span v-else-if="row.restricted" class="schedule-quiet">{{ world.restricted_label || '有固定安排' }}</span>
                  <span v-else class="schedule-quiet">没什么特别的事</span>
                </span>
                <span v-if="row.current" class="schedule-now">此刻</span>
              </li>
            </ol>
            <p v-if="remainingSlots > 0" class="schedule-later">今天还没过完。</p>
            <p v-if="commitmentNote" class="card-note">
              {{ commitmentNote }}
            </p>
          </StellaGlassCard>
        </template>

        <!--
          心境：Core mood_role_daily 的只读投影（companion-mood）。
          没有数据（404，例如角色没有世界模型）就不出现，不拿天气或固定句子顶替。
          drivers 是日程里已展示的活动，这里不再复放。
          expression 只在 ready 且对象完整时显示，并标明是模型生成的自述；其他状态只留 band，不补占位句。
        -->
        <StellaGlassCard
          v-if="moodLoading || moodError || mood"
          padding="md"
          aria-labelledby="mood-title"
        >
          <template #header><h3 id="mood-title" class="card-title">心境</h3></template>
          <div v-if="moodLoading && !mood" class="card-loading">
            <StellaSpinner show-label label="加载中…" />
          </div>
          <div v-else-if="moodError" role="alert">
            <p class="error-message">{{ moodError }}</p>
            <StellaButton size="sm" @click="loadMood()">重试</StellaButton>
          </div>
          <template v-else-if="mood">
            <p class="mood-labels" :class="`band-${mood.band}`">{{ moodBandLabel(mood.band) }}</p>
            <template v-if="moodExpression">
              <p class="mood-expression">{{ moodExpression.text }}</p>
              <p class="mood-expression-note">{{ companionName }}的自述 · 模型生成</p>
            </template>
          </template>
        </StellaGlassCard>

        <!-- 主动消息（G21，D18）：随 world-state 来；旧后端没有这个字段时不显示 -->
        <ProactiveStatusCard
          v-if="world && world.proactive_status !== undefined"
          :status="world.proactive_status"
          :name="companionName"
          :channel-running="world.channel_running"
        />

        <!-- 我们之间：保留数值但弱化，不做进度条 -->
        <StellaGlassCard
          v-if="bondingLoading || bondingError || bonding"
          padding="md"
          class="bond-card"
          aria-labelledby="bond-title"
        >
          <template #header><h3 id="bond-title" class="card-title">我们之间</h3></template>
          <div v-if="bondingLoading" class="card-loading">
            <StellaSpinner show-label label="加载中…" />
          </div>
          <div v-else-if="bondingError" role="alert">
            <p class="error-message">{{ bondingError }}</p>
            <StellaButton size="sm" @click="loadBonding">重试</StellaButton>
          </div>
          <p v-else-if="bonding" class="bond-row">
            <span class="bond-stage">{{ bonding.bond_stage_name }}</span>
            <span class="bond-progress">{{ bonding.bond_progress }}%</span>
          </p>
        </StellaGlassCard>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { StellaButton, StellaGlassCard, StellaSpinner } from '@/components/ui'
import { companionService, moodBandLabel, readyMoodExpression, type CompanionBonding, type CompanionMood } from '@/api/companion'
import {
  getWorldState, scheduleRows, compactSchedule, remainingSlotCount, slotLabel, seasonLabel, weatherLabel, dayKindLabel,
  type WorldState
} from '@/api/world'
import ProactiveStatusCard from '@/components/companion/ProactiveStatusCard.vue'
import SendPausedBanner from '@/components/channels/SendPausedBanner.vue'
import ScheduleRegenerate from '@/components/companion/ScheduleRegenerate.vue'
import { useRoleContextStore } from '@/stores/roleContext'
import { useRolesStore } from '@/stores/roles'
import { failureText, isCanceled, requestFailure } from '@/api/response'
import { useLiveRefresh } from '@/composables/useLiveRefresh'

const roleContextStore = useRoleContextStore()
const rolesStore = useRolesStore()

const bonding = ref<CompanionBonding | null>(null)
const mood = ref<CompanionMood | null>(null)
const moodExpression = computed(() => readyMoodExpression(mood.value))

const bondingLoading = ref(false)
const moodLoading = ref(false)
const bondingError = ref<string | null>(null)
const moodError = ref<string | null>(null)

const portraitFailed = ref(false)
let bondingAbort: AbortController | null = null
let moodAbort: AbortController | null = null

const world = ref<WorldState | null>(null)
const worldLoading = ref(false)
const worldError = ref<string | null>(null)
/** 404 WORLD_NOT_CONFIGURED：角色压根没有世界模型，与「今天没安排」是两回事 */
const worldMissing = ref(false)
let worldAbort: AbortController | null = null
let worldTimer: ReturnType<typeof setInterval> | null = null

/**
 * 定时刷新世界状态。时段边界以小时计，5 分钟足够跟上；
 * 不在前端按本地时钟推算「下一个时段」——世界有自己的时区和 07:00 日界。
 * 跨过 07:00 后后端自然返回新的一天，无需前端判断换日。
 */
const WORLD_REFRESH_MS = 5 * 60 * 1000

const schedule = computed(() => (world.value ? compactSchedule(scheduleRows(world.value)) : []))
const remainingSlots = computed(() => (world.value ? remainingSlotCount(world.value) : 0))
const currentRestricted = computed(() => Boolean(world.value?.restricted_slots.includes(world.value.slot)))

/**
 * 约定相关的一行说明（D6，V1.1.1-TASKS G6）。没有要说的返回 null，整行不显示。
 * - 只有 primary_user_configured === false 才说「还没有指定」：指定了就是指定了，渠道没运行不算没指定
 * - 已指定但渠道没在运行：只说明没有新消息进来，已有的约定照常进入日程
 * - 承诺未叠加时说明原因：静默降级会让「主页与消息说的不一样」无从诊断
 */
const commitmentNote = computed<string | null>(() => {
  const value = world.value
  if (!value) return null
  if (value.primary_user_configured === false) {
    return '还没有指定「这就是我」，聊天里说好的约定不会进入日程。可以在设置的微信渠道里指定。'
  }
  if (!value.commitments_applied) {
    const subject = value.commitment_subject
    if (subject && typeof subject === 'object' && subject.status === 'ambiguous') {
      return `配置了 ${subject.configured_count} 位主用户，无法确定按谁的约定排日程，这里显示的是她自己的基础安排。`
    }
    // 已指定主用户时不再说「还没有配置主用户」，那和上面的 D6 语义矛盾
    if (value.primary_user_configured !== true) return '还没有配置主用户，这里显示的是她自己的基础安排，不含和谁的约定。'
  }
  if (value.primary_user_configured === true && value.channel_running === false) {
    return '微信渠道没在运行，暂时没有新消息进来；已有的约定照常进入日程。'
  }
  return null
})

const currentRoleId = computed(() => roleContextStore.context?.role_id ?? '')
// 名称、简介与立绘来自角色注册表（N2）；立绘带鉴权读成 object URL，没有时显示「立绘待配置」
const registryRole = computed(() => (currentRoleId.value ? rolesStore.byId.get(currentRoleId.value) ?? null : null))
const companionName = computed(() => registryRole.value?.name || currentRoleId.value || '未选择角色')
const portraitUrl = computed(() => (currentRoleId.value ? rolesStore.assetUrl(currentRoleId.value, 'illustration') ?? '' : ''))

async function loadBonding() {
  const context = roleContextStore.context
  if (!context) {
    bonding.value = null
    bondingError.value = null
    return
  }

  bondingAbort?.abort()
  const controller = (bondingAbort = new AbortController())
  bondingLoading.value = true
  bondingError.value = null
  try {
    const result = await companionService.getBonding(context.role_id, controller.signal)
    if (controller.signal.aborted) return
    bonding.value = result
  } catch (error) {
    if (isCanceled(error) || controller.signal.aborted) return
    // 生产 Core 尚无伴侣羁绊数据源（COMPANION-STATUS-CONTRACT.md），404 按「暂无数据」处理而非故障
    if (requestFailure(error).status === 404) {
      bonding.value = null
      return
    }
    bondingError.value = failureText(error)
  } finally {
    if (bondingAbort === controller) bondingLoading.value = false
  }
}

/**
 * @param quiet 定时刷新时为 true：保留旧心境直到新数据到达，刷新失败不覆盖已显示的内容
 */
async function loadMood(quiet = false) {
  const context = roleContextStore.context
  if (!context) {
    mood.value = null
    moodError.value = null
    return
  }

  moodAbort?.abort()
  const controller = (moodAbort = new AbortController())
  if (!quiet) moodLoading.value = true
  moodError.value = null
  try {
    const result = await companionService.getMood(context.role_id, controller.signal)
    if (controller.signal.aborted) return
    mood.value = result
  } catch (error) {
    if (isCanceled(error) || controller.signal.aborted) return
    // 404（含 WORLD_NOT_CONFIGURED）：这个角色没有心境数据，整块不显示
    if (requestFailure(error).status === 404) {
      mood.value = null
      return
    }
    if (!quiet || !mood.value) moodError.value = failureText(error)
  } finally {
    if (moodAbort === controller) moodLoading.value = false
  }
}

/**
 * @param quiet 定时刷新时为 true：保留旧数据直到新数据到达，避免每 5 分钟闪一次 loading
 */
async function loadWorld(quiet = false) {
  const context = roleContextStore.context
  if (!context) {
    world.value = null
    worldError.value = null
    worldMissing.value = false
    return
  }

  worldAbort?.abort()
  const controller = (worldAbort = new AbortController())
  if (!quiet) worldLoading.value = true
  worldError.value = null
  try {
    const result = await getWorldState(context.role_id, { signal: controller.signal })
    if (controller.signal.aborted) return
    world.value = result
    worldMissing.value = false
  } catch (error) {
    if (isCanceled(error) || controller.signal.aborted) return
    const failure = requestFailure(error)
    if (failure.status === 404 && failure.code === 'WORLD_NOT_CONFIGURED') {
      world.value = null
      worldMissing.value = true
      return
    }
    // 静默刷新失败时保留上一次的日程，只在首次加载失败时报错
    if (!quiet || !world.value) worldError.value = failureText(error)
  } finally {
    if (worldAbort === controller) worldLoading.value = false
  }
}

function startWorldTimer() {
  stopWorldTimer()
  worldTimer = setInterval(() => {
    // 后台标签页不刷新；回到前台时由 visibilitychange 补一次
    if (document.visibilityState === 'visible') {
      void loadWorld(true)
      // 新活动成熟后心境与表达会更新，与日程同频刷新
      void loadMood(true)
    }
  }, WORLD_REFRESH_MS)
}

function stopWorldTimer() {
  if (worldTimer !== null) clearInterval(worldTimer)
  worldTimer = null
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible' && roleContextStore.hasContext) {
    void loadWorld(true)
    void loadMood(true)
  }
}

function reload() {
  portraitFailed.value = false
  bonding.value = null
  mood.value = null
  world.value = null
  worldMissing.value = false
  loadBonding()
  loadMood()
  loadWorld()
}

function abortAll() {
  bondingAbort?.abort()
  moodAbort?.abort()
  worldAbort?.abort()
  bondingAbort = null
  moodAbort = null
  worldAbort = null
}

watch(
  () => roleContextStore.context,
  (next, prev) => {
    const changed = next?.role_id !== prev?.role_id
    if (!changed) return
    abortAll()
    reload()
  },
  { flush: 'sync' }
)

// 事件流（N8 §6）：心境、日程变化时安静地重读这一块，不清空已显示的内容
useLiveRefresh({
  mood: () => void loadMood(true),
  schedule: () => void loadWorld(true)
})

onMounted(() => {
  rolesStore.ensureLoaded()
  if (roleContextStore.hasContext) reload()
  startWorldTimer()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  abortAll()
  stopWorldTimer()
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<style scoped>
.companion-overview {
  padding: var(--spacing-xl);
  height: 100%;
  overflow-y: auto;
}

.overview-layout {
  display: grid;
  grid-template-columns: 400px 1fr;
  gap: var(--spacing-xl);
  max-width: 1400px;
  margin: 0 auto;
}

/* 左侧立绘展示 */
.portrait-section {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.portrait-container {
  width: 100%;
  aspect-ratio: 3 / 4;
  border-radius: var(--radius-lg);
  overflow: hidden;
  /* 原紫→青渐变底去掉（渐变名额已用满）；立绘区与卡片同一表面 */
  background: var(--glass-bg);
  border: 1px solid var(--color-border);
}

.portrait-image {
  width: 100%;
  height: 100%;
  object-fit: contain;
  object-position: center bottom;
  display: block;
}

.portrait-placeholder {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
}

.placeholder-hint {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-body);
}

.companion-basic-info {
  text-align: center;
}

.companion-display-name {
  /* 32px 超出 5 级字号，与 F12 其他页面一样收回到 24px */
  font-size: var(--font-size-h3);
  font-weight: var(--font-weight-bold);
  color: var(--color-text-primary);
  margin: 0 0 var(--spacing-sm) 0;
}

.companion-intro {
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
  line-height: var(--line-height-relaxed);
  margin: 0;
}

/* 右侧状态卡片 */
.status-section {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

/* 卡片表面由 StellaGlassCard 提供；标题与正文的间距由卡片的 gap 给出 */
.send-paused-banner {
  margin-bottom: var(--spacing-lg);
}

.card-title {
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
  margin: 0;
}

.card-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-lg);
  color: var(--color-text-secondary);
}

.card-empty {
  margin: 0;
  color: var(--color-text-tertiary);
}

.card-note {
  margin: var(--spacing-md) 0 0;
  padding-top: var(--spacing-sm);
  border-top: 1px solid var(--color-border-light);
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.error-message {
  margin: 0 0 var(--spacing-md);
  color: var(--color-error);
  overflow-wrap: anywhere;
}

/* 此刻 */
.now-where {
  margin: 0 0 var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-primary-cyan);
}

.now-doing {
  margin: 0 0 var(--spacing-md);
  font-size: var(--font-size-title);
  font-weight: var(--font-weight-medium);
  line-height: var(--line-height-normal);
  color: var(--color-text-primary);
}

.now-continues {
  margin: 0 0 var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.now-doing.quiet {
  color: var(--color-text-secondary);
}

.now-ambient {
  margin: 0;
  color: var(--color-text-secondary);
}

.now-fact {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

/* 今天 */
.schedule {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
}

.schedule-row {
  display: grid;
  /* 合并行的标签形如「深夜 – 中午」，固定 48px 会折行 */
  grid-template-columns: minmax(48px, max-content) 1fr auto;
  align-items: baseline;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
  border-left: 1px solid transparent;
}

/* 当前时段：1px 青色描边 + 文字提亮，不做填充、不发光 */
.schedule-row.current {
  border-left-color: var(--color-primary-cyan);
}

.schedule-slot {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.schedule-row.current .schedule-slot {
  color: var(--color-primary-cyan);
}

.schedule-body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.schedule-row.past .schedule-body {
  color: var(--color-text-tertiary);
}

.schedule-row.current .schedule-body {
  color: var(--color-text-primary);
}

/* 没有活动的时段：弱化但给出说明，替代原先的「—」 */
.schedule-continues-label {
  margin-right: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.schedule-quiet,
.schedule-row.current .schedule-quiet {
  color: var(--color-text-tertiary);
}

.schedule-later {
  margin: var(--spacing-sm) 0 0;
  padding-left: var(--spacing-md);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.schedule-now {
  font-size: var(--font-size-small);
  color: var(--color-primary-cyan);
  white-space: nowrap;
}

/* 心境 */
.mood-labels {
  margin: 0;
  font-size: var(--font-size-subhead);
  color: var(--color-text-primary);
}

/* 档位只用文字色区分，不做填充、不发光；low 用弱色而非红色，低落不是错误 */
.mood-labels.band-low {
  color: var(--color-text-secondary);
}

.mood-expression {
  margin: var(--spacing-md) 0 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

/* 标明出处：模型生成的主观表达，不是经历陈述 */
.mood-expression-note {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

/* 我们之间：数值保留但弱化——小字右对齐，无进度条、无强调色 */
.bond-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--spacing-md);
  margin: 0;
}

.bond-stage {
  color: var(--color-text-primary);
}

.bond-progress {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

@media (max-width: 1280px) {
  .overview-layout {
    grid-template-columns: 1fr;
  }

  .portrait-section {
    flex-direction: row;
    align-items: flex-start;
  }

  .portrait-container {
    width: 200px;
    flex-shrink: 0;
  }
}
</style>
