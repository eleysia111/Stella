<template>
  <div class="providers">
    <!-- 设为使用中 / 改了使用中的供应商，后端说要重启时才出现（N1、R6）；重启成功后随 pending_restart 消失 -->
    <StellaAlert
      v-if="restartTitle"
      type="warning"
      :title="restartTitle"
      description="伴侣在重启前仍使用原来的模型。"
    >
      <template #actions>
        <RestartServiceButton size="sm" />
      </template>
    </StellaAlert>

    <!-- 旧版本地保存的供应商：一次性迁移（规划 §5.9 最后一条） -->
    <StellaAlert
      v-if="migration.plan && migration.plan.candidates.length"
      type="info"
      :title="`发现 ${migration.plan.candidates.length} 个旧版本地保存的供应商`"
    >
      旧版设置页把供应商存在了浏览器里。导入后由本机服务保存；密钥不会随迁移提交，导入后请逐个重新填写。
      <template v-if="migration.failed.length">导入失败 {{ migration.failed.length }} 个，可以重试。</template>
      <template #actions>
        <StellaButton size="sm" variant="primary" :loading="migration.running" @click="runMigration">导入</StellaButton>
        <StellaButton size="sm" variant="text" :disabled="migration.running" @click="dismissMigration">不导入</StellaButton>
      </template>
    </StellaAlert>
    <StellaInlineError v-if="migration.failure" :error="migration.failure" :retry="runMigration" />

    <div class="providers__panel">
      <ProviderList
        :items="store.items"
        :selected-id="creating ? null : selectedId"
        :loading="store.loading"
        :error="store.loadError"
        :adding="creating"
        @select="select"
        @add="startCreate"
      />

      <div class="providers__detail">
        <!-- 只给状态码文案会让人以为是供应商出了问题，先说清楚读不到的是列表 -->
        <template v-if="store.loadError">
          <p class="providers__note">
            {{ store.items.length ? '刷新供应商列表失败，下面显示的是上次读到的内容。' : '读不到供应商列表，暂时无法查看和修改供应商。' }}
          </p>
          <StellaInlineError :error="store.loadError" :retry="store.load" />
        </template>

        <ProviderForm
          v-if="creating || selected"
          ref="formRef"
          :key="creating ? 'new' : selected!.id"
          :provider="creating ? null : selected"
          @saved="onSaved"
          @cancel="cancelCreate"
        />
        <StellaEmpty
          v-else-if="store.loaded && !store.items.length"
          title="还没有供应商"
          description="添加一个模型服务，伴侣才能说话。本地运行的 Ollama、LM Studio 也可以。"
        >
          <template #action>
            <StellaButton variant="primary" :icon="Plus" @click="startCreate">添加供应商</StellaButton>
          </template>
        </StellaEmpty>
        <StellaEmpty
          v-else-if="store.loaded"
          size="sm"
          title="选择左侧的供应商"
          description="查看和修改它的地址、密钥与模型，或者测试能不能用。"
        />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter, onBeforeRouteLeave } from 'vue-router'
import { Plus } from '@element-plus/icons-vue'
import { StellaAlert, StellaButton, StellaEmpty, StellaInlineError, feedback } from '@/components/ui'
import RestartServiceButton from '@/components/common/RestartServiceButton.vue'
import ProviderList from '@/components/providers/ProviderList.vue'
import ProviderForm from '@/components/providers/ProviderForm.vue'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useProvidersStore } from '@/stores/providers'
import { useSystemStore } from '@/stores/system'
import { LEGACY_PROVIDERS_KEY, planLegacyMigration, type LegacyMigrationPlan } from '@/utils/providers'
import type { ProviderInput } from '@/api/settings'

/**
 * 供应商中心 /providers（规划 §5.9）：左栏列表 + 右栏详情。
 * 当前选中的供应商写在 ?id= 里，刷新和从控制台跳过来都能定位。
 */
const store = useProvidersStore()
const systemStore = useSystemStore()
const route = useRoute()
const router = useRouter()

const creating = ref(false)
const formRef = ref<InstanceType<typeof ProviderForm> | null>(null)

/**
 * 待重启以系统状态（N5 pending_restart 里 kind=provider 的条目）为准，重启成功后自然消失、刷新页面也还在；
 * 系统状态读不到时退回写接口刚返回的 requires_restart。
 */
const restartTitle = computed(() => {
  if (systemStore.state) {
    const pending = systemStore.pendingRestart.find(item => item.kind === 'provider')
    return pending ? `${pending.label}，重启服务后生效` : ''
  }
  const notice = store.notice
  if (!notice?.requiresRestart) return ''
  return notice.kind === 'activated' ? '已切换，重启服务后生效' : '已保存，重启服务后生效'
})

// 写接口说要重启时重读系统状态，让横幅和控制台的待处理一致
watch(() => store.notice, notice => {
  if (notice?.requiresRestart) void systemStore.fetchState()
})

const selectedId = computed(() => (typeof route.query.id === 'string' ? route.query.id : null))
const selected = computed(() => store.items.find(item => item.id === selectedId.value) ?? null)

/** 有未保存的修改时先确认，避免切换供应商或离开页面时丢掉输入 */
async function confirmDiscard(): Promise<boolean> {
  if (!formRef.value?.dirty) return true
  return feedback.confirm({
    title: '放弃未保存的修改？',
    message: '当前表单里的修改还没有保存，离开后会丢失。',
    confirmText: '放弃修改',
    danger: true
  })
}

async function select(id: string) {
  if (id === selectedId.value && !creating.value) return
  if (!(await confirmDiscard())) return
  creating.value = false
  void router.replace({ query: { ...route.query, id } })
}

async function startCreate() {
  if (!(await confirmDiscard())) return
  creating.value = true
}

function cancelCreate() {
  creating.value = false
}

function onSaved(id: string) {
  creating.value = false
  if (id !== selectedId.value) void router.replace({ query: { ...route.query, id } })
}

onBeforeRouteLeave(() => confirmDiscard())

// 没有指定 id、或选中的刚被删除时：默认选中使用中的那个，其次第一个；列表空了就去掉 id。
// 删除后表单随之卸载，收不到它的事件，所以统一在这里对齐。
watch(() => store.items, items => {
  if (creating.value || selected.value) return
  const { id: _stale, ...rest } = route.query
  const fallback = items.find(item => item.active) ?? items[0]
  if (fallback) void router.replace({ query: { ...rest, id: fallback.id } })
  else if (selectedId.value) void router.replace({ query: rest })
})

// ---------------------------------------------------------------- 旧 localStorage 迁移

const migration = reactive<{
  plan: LegacyMigrationPlan | null
  running: boolean
  failed: ProviderInput[]
  failure: RequestFailure | null
}>({ plan: null, running: false, failed: [], failure: null })

function readLegacy(): string | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage.getItem(LEGACY_PROVIDERS_KEY)
  } catch (error) {
    console.error('Failed to read legacy providers from localStorage:', error)
    return null
  }
}

function dropLegacy() {
  try {
    localStorage.removeItem(LEGACY_PROVIDERS_KEY)
  } catch (error) {
    console.error('Failed to remove legacy providers from localStorage:', error)
  }
}

/** 列表读到之后才能判断哪些已经在后端存在；没有可导入的条目就直接清掉旧数据 */
function planMigration() {
  const plan = planLegacyMigration(readLegacy(), store.items)
  if (!plan) return
  if (!plan.candidates.length) {
    dropLegacy()
    return
  }
  migration.plan = plan
}

async function runMigration() {
  const plan = migration.plan
  if (!plan) return
  migration.running = true
  migration.failure = null
  const pending = migration.failed.length ? migration.failed : plan.candidates
  const failed: ProviderInput[] = []
  for (const candidate of pending) {
    try {
      await store.create(candidate)
    } catch (error) {
      failed.push(candidate)
      migration.failure = requestFailure(error)
    }
  }
  migration.failed = failed
  migration.running = false
  if (failed.length) return
  dropLegacy()
  migration.plan = null
  feedback.success(`已导入 ${pending.length} 个供应商，请逐个补填密钥`)
}

async function dismissMigration() {
  const confirmed = await feedback.confirm({
    title: '不导入旧供应商？',
    message: '浏览器里保存的旧供应商会被清除，之后不会再提示。',
    confirmText: '清除'
  })
  if (!confirmed) return
  dropLegacy()
  migration.plan = null
  migration.failed = []
  migration.failure = null
}

onMounted(async () => {
  void systemStore.fetchState()
  await store.load()
  if (!store.loadError) planMigration()
})
</script>

<style scoped>
.providers {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  height: 100%;
  min-height: 0;
}

/* 表单区不用毛玻璃（DESIGN.md：玻璃拟态不扩展到表单输入框），用实色表面 */
.providers__panel {
  display: flex;
  flex: 1;
  min-height: 480px;
  overflow: hidden;
  background-color: var(--color-bg-secondary);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
}

.providers__note {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-normal);
  color: var(--color-text-secondary);
}

.providers__detail {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: var(--spacing-lg);
  min-width: 0;
  overflow-y: auto;
  padding: var(--spacing-xl);
}
</style>
