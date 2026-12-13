<template>
  <div class="surfing">
    <header class="surfing__header">
      <h1 class="surfing__title">她在看什么</h1>
      <p class="surfing__subtitle">
        她读过的链接和自己在 B 站看的视频，每条记一句想法，留 7 天；聊天里合适的时候会分享给别人，附上原链接。
      </p>
    </header>

    <StellaGlassCard v-if="!roleId" padding="lg">
      <StellaEmpty illustration="role" title="还没有选择要查看的角色" description="冲浪设置和念头池属于某个角色。请在顶栏「当前伴侣」里选一个角色。" />
    </StellaGlassCard>

    <StellaSkeleton v-else-if="loading && !settings" :rows="6" />
    <StellaInlineError v-else-if="loadError && !settings" :error="loadError" :retry="load" />

    <template v-else-if="settings">
      <StellaInlineError v-if="loadError" :error="loadError" :retry="load" />

      <!-- 设置：开关和数量一起保存（D27 §5 PATCH） -->
      <StellaGlassCard title="冲浪设置" padding="lg">
        <div class="surfing__stack">
          <div class="surfing__item">
            <StellaSwitch v-model="draft.enabled" label="让她看外面的内容" :disabled="saving" />
            <p class="surfing__hint">默认关。关着时什么都不读，念头池里已有的内容照常到期。</p>
          </div>

          <div class="surfing__field">
            <span class="surfing__label">每天最多主动分享几条</span>
            <StellaInputNumber v-model="draft.dailyShareLimit" :min="0" :max="SURFING_LIMITS.dailyShareMax" :step="1" :precision="0" aria-label="每天最多主动分享几条" :disabled="saving" />
            <p class="surfing__hint">0 表示只记进念头池、不主动分享；别人问起「链接发我」时照样会给。同一条不会分享回给发链接的人。</p>
          </div>

          <div v-if="settings.sources.user_shared" class="surfing__item">
            <StellaSwitch v-model="draft.userShared" label="读别人在微信里发给她的链接" :disabled="saving" />
            <p class="surfing__hint">只有真的读到了正文的链接才记进念头池，读不到的不记。</p>
          </div>

          <template v-if="settings.sources.bilibili">
            <div class="surfing__divider" role="separator" />
            <div class="surfing__item">
              <StellaSwitch v-model="draft.bilibili" label="自己刷 B 站" :disabled="saving" />
              <p class="surfing__hint">
                只在她日程里空闲的时候看，Stella 没开就不看、也不补。读标题、简介、弹幕、热评，登录后再加字幕；打开下面的「看视频的画面」时还会下载视频看画面。不点赞、不评论、不关注，也不上报观看记录。
              </p>
            </div>

            <div class="surfing__grid">
              <div class="surfing__field">
                <span class="surfing__label">关注的分区（最多 {{ SURFING_LIMITS.zones }} 个）</span>
                <StellaSelect
                  v-model="draft.zones"
                  :options="zoneOptions"
                  multiple
                  clearable
                  placeholder="不选就看全站热门"
                  aria-label="关注的分区"
                  :disabled="saving"
                  :error="zonesError || undefined"
                />
              </div>
              <div class="surfing__field">
                <span class="surfing__label">每天最多看几个视频</span>
                <StellaInputNumber
                  v-model="draft.dailyReadLimit"
                  :min="SURFING_LIMITS.dailyReadMin"
                  :max="SURFING_LIMITS.dailyReadMax"
                  :step="1"
                  :precision="0"
                  aria-label="每天最多看几个视频"
                  :disabled="saving"
                />
              </div>
            </div>

            <div class="surfing__field">
              <span class="surfing__label">关注的 UP 主（最多 {{ SURFING_LIMITS.upUids }} 个）</span>
              <StellaTextarea
                v-model="draft.upUidsText"
                :rows="3"
                placeholder="每行一个：UID 数字，或者直接粘贴空间链接 space.bilibili.com/…"
                aria-label="关注的 UP 主"
                :disabled="saving"
                :error="uidsError || undefined"
              />
              <p v-if="!uidsError && parsedUids.uids.length" class="surfing__hint">会保存 {{ parsedUids.uids.length }} 个：{{ parsedUids.uids.join('、') }}</p>
            </div>

            <!-- D28 §10.3：看画面不归总开关管，单独一行；微信里收到视频链接时看不看也只看它 -->
            <div class="surfing__divider" role="separator" />
            <div class="surfing__item">
              <StellaSwitch v-model="draft.watchFrames" label="看视频的画面" :disabled="saving" />
              <p class="surfing__hint">
                微信里收到视频链接时也会下载来看：先回一句，看完再接着说。这一项不受上面「让她看外面的内容」和 B 站登录影响；关掉就只看文字。
              </p>
            </div>

            <div class="surfing__grid">
              <div class="surfing__item">
                <StellaSwitch
                  v-model="draft.nativeVideo"
                  label="原生视频（连声音一起看）"
                  :disabled="saving || !draft.watchFrames || (!draft.nativeVideo && !videoTestReady)"
                />
                <p class="surfing__hint">{{ nativeHint }}</p>
              </div>
              <div class="surfing__field">
                <span class="surfing__label">原生视频每天最多几次</span>
                <StellaInputNumber
                  v-model="draft.nativeDailyLimit"
                  :min="0"
                  :max="SURFING_LIMITS.nativeDailyMax"
                  :step="1"
                  :precision="0"
                  aria-label="原生视频每天最多几次"
                  :disabled="saving || !draft.nativeVideo"
                />
              </div>
            </div>
            <StellaAlert
              v-if="settings.sources.bilibili.native_video && !settings.sources.bilibili.native_video_ready && draft.watchFrames"
              type="warning"
              title="原生视频暂时没在用"
              description="测试结果对现在的对话模型不适用（换过供应商或模型），这段时间改用故事板。到下面「视频输入测试」重新测一次就会恢复。"
            />

            <!-- D28 §11.7（G41）：微信里收到的视频和自己刷共用；B 站请求间隔、预算、只读这些底线不开放 -->
            <StellaCollapse v-model="advancedOpen" :items="advancedItems">
              <template #watch>
                <div class="surfing__stack">
                  <div class="surfing__advanced">
                    <div class="surfing__field">
                      <span class="surfing__label">下载画质上限</span>
                      <StellaSegmented v-model="maxHeight" :options="heightOptions" ariaLabel="下载画质上限" :disabled="advancedDisabled" />
                      <p class="surfing__hint">画质越高下载越久。截图看画面 360p 就够，更高主要给原生视频用。</p>
                    </div>
                    <div class="surfing__field">
                      <span class="surfing__label">一次最多下载（MB）</span>
                      <StellaInputNumber
                        v-model="draft.watch.max_download_mb"
                        :min="VIDEO_WATCH_LIMITS.downloadMb[0]"
                        :max="VIDEO_WATCH_LIMITS.downloadMb[1]"
                        :step="4"
                        :precision="0"
                        aria-label="一次最多下载多少 MB"
                        :disabled="advancedDisabled"
                      />
                      <p class="surfing__hint">360p 下 10 分钟的视频大约 15 MB。原生视频另外最多 20 MB。</p>
                    </div>
                    <div class="surfing__field">
                      <span class="surfing__label">取视频最多等（秒）</span>
                      <StellaInputNumber
                        v-model="draft.watch.fetch_seconds"
                        :min="VIDEO_WATCH_LIMITS.fetchSeconds[0]"
                        :max="VIDEO_WATCH_LIMITS.fetchSeconds[1]"
                        :step="10"
                        :precision="0"
                        aria-label="取视频最多等多少秒"
                        :disabled="advancedDisabled"
                      />
                      <p class="surfing__hint">到点还没下到画面，她会说网卡没看成；下到一部分就看那一部分。</p>
                    </div>
                    <div class="surfing__field">
                      <span class="surfing__label">只看前几分钟</span>
                      <StellaInputNumber
                        v-model="draft.watch.max_minutes"
                        :min="VIDEO_WATCH_LIMITS.maxMinutes[0]"
                        :max="VIDEO_WATCH_LIMITS.maxMinutes[1]"
                        :step="1"
                        :precision="0"
                        aria-label="只看前几分钟"
                        :disabled="advancedDisabled"
                      />
                      <p class="surfing__hint">更长的视频只看开头这一段，她会照实说只看了前面。</p>
                    </div>
                    <div class="surfing__field">
                      <span class="surfing__label">截几张画面</span>
                      <StellaSelect v-model="frameCount" :options="frameOptions" aria-label="截几张画面" :disabled="advancedDisabled" />
                      <p class="surfing__hint">自动：5 分钟以内 8 张，更长 12 张。张数越多每张越小。</p>
                    </div>
                    <div class="surfing__field">
                      <span class="surfing__label">写感想最多等（秒）</span>
                      <StellaInputNumber
                        v-model="draft.watch.model_timeout_seconds"
                        :min="VIDEO_WATCH_LIMITS.modelSeconds[0]"
                        :max="VIDEO_WATCH_LIMITS.modelSeconds[1]"
                        :step="10"
                        :precision="0"
                        aria-label="写感想最多等多少秒"
                        :disabled="advancedDisabled"
                      />
                      <p class="surfing__hint">模型这么久没写完会再试一次。开始看了就会看完，最多 10 分钟。</p>
                    </div>
                  </div>
                  <div class="surfing__actions">
                    <StellaButton variant="text" :disabled="advancedDisabled || advancedIsDefault" @click="resetWatch">恢复默认</StellaButton>
                  </div>
                </div>
              </template>
            </StellaCollapse>
          </template>

          <StellaInlineError v-if="saveError" :error="saveError" />
          <div class="surfing__actions">
            <StellaButton variant="ghost" :disabled="!dirty || saving" @click="resetDraft">撤销修改</StellaButton>
            <StellaButton variant="primary" :loading="saving" :disabled="!dirty || Boolean(uidsError || zonesError)" @click="save">保存</StellaButton>
          </div>
        </div>
      </StellaGlassCard>

      <!-- 登录是整台机器一个账号，和查看哪个角色无关（D27 §6.2） -->
      <StellaGlassCard v-if="settings.sources.bilibili" title="B 站账号" chip="整台电脑共用" padding="lg">
        <BilibiliLoginPanel :source="settings.sources.bilibili" @changed="load" />
      </StellaGlassCard>

      <StellaGlassCard v-if="settings.sources.bilibili" title="视频输入测试" chip="整台电脑共用" padding="lg">
        <VideoInputTestPanel @result="value => (videoTest = value)" @tested="load" />
      </StellaGlassCard>

      <StellaGlassCard title="念头池" padding="lg">
        <ThoughtPool ref="pool" :role-id="roleId" :counts="settings.thought_counts" />
      </StellaGlassCard>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaCollapse,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaInputNumber,
  StellaSegmented,
  StellaSelect,
  StellaSkeleton,
  StellaSwitch,
  StellaTextarea,
  feedback
} from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  SURFING_LIMITS,
  VIDEO_WATCH_DEFAULTS,
  VIDEO_WATCH_LIMITS,
  surfingService,
  type SurfingPatch,
  type SurfingSettings,
  type VideoInputTest,
  type VideoWatchSettings
} from '@/api/surfing'
import BilibiliLoginPanel from '@/components/surfing/BilibiliLoginPanel.vue'
import ThoughtPool from '@/components/surfing/ThoughtPool.vue'
import VideoInputTestPanel from '@/components/surfing/VideoInputTestPanel.vue'
import { useLiveRefresh } from '@/composables/useLiveRefresh'
import { useRoleContextStore } from '@/stores/roleContext'
import { BILIBILI_ZONES, nativeVideoHint, parseUpUids, videoTestSummary, zoneLabel } from '@/utils/surfingPresentation'

/**
 * G37「她在看什么」（D27 §5、§6，V1.2-TASKS §3）。
 * - 设置按当前查看的角色读写；开关和数量改完一起「保存」，PATCH 只发 sources 里存在的来源，不发只读字段
 * - 关注的 UP 主允许粘贴空间链接，前端取出数字再提交；认不出的片段列出来，改好之前不能保存
 * - B 站账号是整台电脑一个，登录区单独一张卡
 * - v1.3 G39（D28 §4.2、§6、§10.3）：看画面、原生视频、原生每天几次跟着设置一起保存；
 *   原生视频要先通过「视频输入测试」（整台电脑一份，单独一张卡），测完重读设置拿 native_video_ready
 * - K69 / G41（D28 §11.7）：「看视频的高级设置」折叠区，跟着设置一起保存；数字框清空时沿用原值
 */
const roleContextStore = useRoleContextStore()
const roleId = computed(() => roleContextStore.context?.role_id?.trim() ?? '')

const settings = ref<SurfingSettings | null>(null)
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const saving = ref(false)
const saveError = ref<RequestFailure | null>(null)
const pool = ref<InstanceType<typeof ThoughtPool> | null>(null)
let controller: AbortController | null = null

const draft = reactive({
  enabled: false,
  dailyShareLimit: 2 as number | null,
  userShared: true,
  bilibili: false,
  zones: [] as number[],
  upUidsText: '',
  dailyReadLimit: 5 as number | null,
  watchFrames: true,
  nativeVideo: false,
  nativeDailyLimit: 3 as number | null,
  watch: { ...VIDEO_WATCH_DEFAULTS } as Record<keyof VideoWatchSettings, number | null>
})

const advancedOpen = ref<string[]>([])
const advancedItems = [{ name: 'watch', title: '看视频的高级设置', description: '画质、下载上限、等多久、截几张画面' }]
const advancedDisabled = computed(() => saving.value || !draft.watchFrames)
const heightOptions = VIDEO_WATCH_LIMITS.heights.map(height => ({ value: height, label: `${height}p` }))
const frameOptions = [
  { value: 0, label: '自动' },
  ...Array.from({ length: VIDEO_WATCH_LIMITS.frameCount[1] - VIDEO_WATCH_LIMITS.frameCount[0] + 1 }, (_, index) => {
    const count = VIDEO_WATCH_LIMITS.frameCount[0] + index
    return { value: count, label: `${count} 张` }
  })
]

/** 存下来的值，旧后端没有 watch 时按默认 */
function storedWatch(value: SurfingSettings | null): VideoWatchSettings {
  return { ...VIDEO_WATCH_DEFAULTS, ...(value?.sources.bilibili?.watch ?? {}) }
}

/** 草稿里清空的数字框沿用存下来的值 */
function draftWatch(value: SurfingSettings): VideoWatchSettings {
  const stored = storedWatch(value)
  const out = { ...stored }
  for (const key of Object.keys(stored) as (keyof VideoWatchSettings)[]) {
    const item = draft.watch[key]
    if (item !== null) (out as Record<string, number>)[key] = item
  }
  return out
}

// 画质和帧数是选项，不会被清空；单独包一层，免得把 null 交给选项积木
const maxHeight = computed({
  get: () => draft.watch.max_height ?? VIDEO_WATCH_DEFAULTS.max_height,
  set: (value: unknown) => (draft.watch.max_height = Number(value))
})
const frameCount = computed({
  get: () => draft.watch.frame_count ?? VIDEO_WATCH_DEFAULTS.frame_count,
  set: (value: unknown) => (draft.watch.frame_count = Number(value))
})

const advancedIsDefault = computed(() =>
  (Object.keys(VIDEO_WATCH_DEFAULTS) as (keyof VideoWatchSettings)[]).every(key => draft.watch[key] === VIDEO_WATCH_DEFAULTS[key])
)

function resetWatch() {
  Object.assign(draft.watch, VIDEO_WATCH_DEFAULTS)
}

const videoTest = ref<VideoInputTest | null>(null)
const videoTestReady = computed(() => videoTestSummary(videoTest.value).ready)
const nativeHint = computed(() => nativeVideoHint({ watch_frames: draft.watchFrames, native_video: draft.nativeVideo }, videoTestReady.value))

const zoneOptions = computed(() => {
  const known = BILIBILI_ZONES.map(zone => ({ value: zone.value, label: zone.label }))
  // 已保存但不在内置表里的分区编号也列出来，免得一保存就丢
  const extra = (settings.value?.sources.bilibili?.zones ?? []).filter(zone => !known.some(item => item.value === zone))
  return [...known, ...extra.map(zone => ({ value: zone, label: zoneLabel(zone) }))]
})

const parsedUids = computed(() => parseUpUids(draft.upUidsText))
const uidsError = computed(() => {
  if (parsedUids.value.invalid.length) return `认不出：${parsedUids.value.invalid.join('、')}。只能填 UID 数字或 space.bilibili.com/ 开头的空间链接`
  if (parsedUids.value.uids.length > SURFING_LIMITS.upUids) return `最多关注 ${SURFING_LIMITS.upUids} 个 UP 主，现在是 ${parsedUids.value.uids.length} 个`
  return ''
})
const zonesError = computed(() => (draft.zones.length > SURFING_LIMITS.zones ? `最多选 ${SURFING_LIMITS.zones} 个分区，现在是 ${draft.zones.length} 个` : ''))

function fill(value: SurfingSettings) {
  draft.enabled = value.enabled
  draft.dailyShareLimit = value.daily_share_limit
  draft.userShared = value.sources.user_shared?.enabled ?? false
  const bilibili = value.sources.bilibili
  draft.bilibili = bilibili?.enabled ?? false
  draft.zones = [...(bilibili?.zones ?? [])]
  draft.upUidsText = (bilibili?.up_uids ?? []).join('\n')
  draft.dailyReadLimit = bilibili?.daily_read_limit ?? 5
  draft.watchFrames = bilibili?.watch_frames ?? true
  draft.nativeVideo = bilibili?.native_video ?? false
  draft.nativeDailyLimit = bilibili?.native_video_daily_limit ?? 3
  Object.assign(draft.watch, storedWatch(value))
}

/** 由草稿拼出 PATCH；数字框清空时沿用原值 */
function buildPatch(value: SurfingSettings): SurfingPatch {
  const patch: SurfingPatch = {
    enabled: draft.enabled,
    daily_share_limit: draft.dailyShareLimit ?? value.daily_share_limit
  }
  const sources: NonNullable<SurfingPatch['sources']> = {}
  if (value.sources.user_shared) sources.user_shared = { enabled: draft.userShared }
  if (value.sources.bilibili) {
    sources.bilibili = {
      enabled: draft.bilibili,
      zones: [...draft.zones],
      up_uids: parsedUids.value.uids,
      daily_read_limit: draft.dailyReadLimit ?? value.sources.bilibili.daily_read_limit,
      watch_frames: draft.watchFrames,
      native_video: draft.nativeVideo,
      native_video_daily_limit: draft.nativeDailyLimit ?? value.sources.bilibili.native_video_daily_limit,
      watch: draftWatch(value)
    }
  }
  if (Object.keys(sources).length) patch.sources = sources
  return patch
}

function currentPatch(value: SurfingSettings): SurfingPatch {
  const patch: SurfingPatch = { enabled: value.enabled, daily_share_limit: value.daily_share_limit }
  const sources: NonNullable<SurfingPatch['sources']> = {}
  if (value.sources.user_shared) sources.user_shared = { enabled: value.sources.user_shared.enabled }
  const bilibili = value.sources.bilibili
  if (bilibili) {
    sources.bilibili = {
      enabled: bilibili.enabled, zones: [...bilibili.zones], up_uids: [...bilibili.up_uids], daily_read_limit: bilibili.daily_read_limit,
      watch_frames: bilibili.watch_frames, native_video: bilibili.native_video, native_video_daily_limit: bilibili.native_video_daily_limit,
      watch: storedWatch(value)
    }
  }
  if (Object.keys(sources).length) patch.sources = sources
  return patch
}

const dirty = computed(() => {
  const value = settings.value
  return Boolean(value) && JSON.stringify(buildPatch(value!)) !== JSON.stringify(currentPatch(value!))
})

async function load() {
  const id = roleId.value
  if (!id) {
    settings.value = null
    return
  }
  controller?.abort()
  const current = (controller = new AbortController())
  loading.value = true
  try {
    const value = await surfingService.get(id, current.signal)
    // 有没保存的修改时只更新只读部分（登录、停用、计数），不冲掉草稿
    const keepDraft = settings.value !== null && dirty.value
    settings.value = value
    if (!keepDraft) fill(value)
    loadError.value = null
  } catch (caught) {
    if (isCanceled(caught)) return
    loadError.value = requestFailure(caught)
  } finally {
    if (controller === current) loading.value = false
  }
}

function resetDraft() {
  if (settings.value) fill(settings.value)
  saveError.value = null
}

async function save() {
  const value = settings.value
  if (!value || uidsError.value || zonesError.value) return
  saving.value = true
  saveError.value = null
  try {
    const next = await surfingService.update(roleId.value, buildPatch(value))
    settings.value = next
    fill(next)
    feedback.success('冲浪设置已保存')
  } catch (caught) {
    saveError.value = requestFailure(caught)
  } finally {
    saving.value = false
  }
}

watch(roleId, () => {
  settings.value = null
  saveError.value = null
  void load()
}, { immediate: true })

// 收到链接、她读完记想法、分享出去都伴随一轮对话（memory 事件）；这时重读计数、登录状态和列表。B 站自己刷没有事件，靠「刷新」
useLiveRefresh({ memory: () => {
  void load()
  void pool.value?.reload()
} })

onBeforeUnmount(() => controller?.abort())
</script>

<style scoped>
.surfing {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  max-width: 880px;
}

.surfing__title {
  margin: 0;
  font-size: var(--font-size-h2);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.surfing__subtitle {
  margin: var(--spacing-xs) 0 0;
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.surfing__stack {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.surfing__item,
.surfing__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.surfing__grid {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: var(--spacing-lg);
}

.surfing__label {
  font-weight: var(--font-weight-medium);
  color: var(--color-text-primary);
}

.surfing__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.surfing__divider {
  height: 1px;
  background: var(--color-border-light);
}

.surfing__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

.surfing__advanced {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-lg);
}

@media (max-width: 720px) {
  .surfing__grid,
  .surfing__advanced {
    grid-template-columns: 1fr;
  }
}
</style>
