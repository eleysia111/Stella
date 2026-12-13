<template>
  <StellaGlassCard title="导入已有数据" padding="lg">
    <div class="import">
      <p class="import__text">
        把以前用 Stella 命令行版攒下的数据（如 <code>D:\stella</code>）一次性导入到一个角色。不会自动迁移；源目录只读，不会被修改或删除。
        要导入的角色不必是正在运行的伴侣，导入也不会切换伴侣。
      </p>

      <!-- 1 选择源目录与目标角色 -->
      <div class="import__form">
        <label class="import__field">
          <span class="import__label">源目录（绝对路径）</span>
          <span class="import__path">
            <StellaInput
              v-model="sourceDir"
              class="import__path-input"
              placeholder="D:\stella"
              aria-label="源目录"
              :disabled="locked"
              :error="pathError"
            />
            <StellaButton v-if="canBrowse" variant="secondary" :loading="browsing" :disabled="locked" @click="browse">浏览…</StellaButton>
          </span>
        </label>
        <label class="import__field">
          <span class="import__label">导入到哪个角色</span>
          <StellaSelect
            v-model="targetRole"
            :options="roleOptions"
            :loading="rolesStore.loading"
            :disabled="locked"
            placeholder="选择角色"
            empty-text="没有可以导入的角色"
            aria-label="目标角色"
          />
        </label>
      </div>
      <p class="import__hint">
        {{ canBrowse ? '点「浏览…」选文件夹，也可以直接粘贴地址。' : '在资源管理器里复制文件夹地址后粘贴到这里。' }}不能选当前桌面数据目录或安装目录。
      </p>
      <StellaInlineError v-if="browseFailure" :error="browseFailure" />
      <div class="import__actions">
        <StellaButton v-if="phase !== 'form'" variant="ghost" :disabled="phase === 'running' || previewing" @click="startOver">重新选择</StellaButton>
        <StellaButton
          variant="secondary"
          :loading="previewing"
          :disabled="!canPreview || phase === 'running'"
          @click="runPreview()"
        >
          {{ preview ? '重新预览' : '预览' }}
        </StellaButton>
      </div>

      <StellaInlineError v-if="previewFailure" :error="previewFailure" />
      <p v-if="previewFailure && reasonOf(previewFailure)" class="import__reason" role="alert">{{ reasonOf(previewFailure) }}</p>

      <!-- 2 预览 -->
      <section v-if="preview && phase === 'preview'" class="import__section" aria-labelledby="import-preview-title">
        <h4 id="import-preview-title" class="import__subtitle">预览：导入到「{{ roleName(preview.target_role_id) }}」</h4>
        <StellaEmpty
          v-if="preview.scopes.length === 0"
          size="sm"
          illustration="data"
          title="这个目录里没有可导入的数据"
          description="数据库里没有任何对话范围的记录。确认选的是用过的 Stella 数据目录。"
        />
        <template v-else>
          <StellaKeyValue :items="summaryItems" :columns="3" />

          <div class="import__block">
            <p class="import__label">要并入的数据（私聊和群聊会合成一份，同一个人只有一份记忆）</p>
            <ul class="import__rows">
              <li v-for="row in preview.scopes" :key="row.source_scope" class="import__row">
                <span class="import__scope"><code>{{ row.source_scope }}</code></span>
                <span class="import__arrow" aria-hidden="true">→</span>
                <span class="import__target">
                  <template v-if="row.mapping === 'required'">
                    <StellaCheckbox
                      v-model="mappingDraft[row.source_scope]"
                      :label="`确认把这批${kindText(row.kind)}数据并入「${roleName(preview.target_role_id)}」`"
                      :disabled="previewing"
                    />
                  </template>
                  <template v-else-if="row.target_scope && row.mapping !== 'not_selected'">
                    <span>{{ kindText(row.kind) }}，并入这个角色</span>
                    <StellaBadge v-if="row.mapping === 'confirmed'" text="已确认" />
                  </template>
                  <span v-else class="import__muted">{{ MAPPING_TEXT[row.mapping] }}</span>
                </span>
                <span class="import__count">{{ row.rows }} 行</span>
              </li>
            </ul>
            <div v-if="hasRequired" class="import__actions">
              <StellaButton variant="secondary" size="sm" :loading="previewing" :disabled="!mappingComplete" @click="runPreview(true)">
                按确认的结果重新预览
              </StellaButton>
            </div>
          </div>

          <p v-if="rolesText" class="import__hint">{{ rolesText }}</p>

          <div class="import__block">
            <p class="import__label">按数据表</p>
            <StellaTable :data="tableRows" :columns="TABLE_COLUMNS" row-key="table" empty-text="已对应的范围里没有可导入的记录" />
            <p v-if="emptyTableCount && tableRows.length" class="import__hint">其余 {{ emptyTableCount }} 张表在这些范围里没有记录。</p>
          </div>

          <StellaAlert
            v-for="code in preview.blocking"
            :key="code"
            :type="code === 'CONFLICT' ? 'error' : 'warning'"
            :title="BLOCKING_TEXT[code]?.title ?? code"
            :description="blockingDescription(code)"
          />
          <p class="import__hint">
            <template v-if="preview.skipped_tables.length">不会导入：{{ preview.skipped_tables.map(tableLabel).join('、') }}。</template>
            渠道密钥、微信登录状态和供应商密钥都不在导入范围内。预览在 {{ timeOf(preview.expires_at) }} 前有效。
          </p>
          <div class="import__actions">
            <StellaButton variant="secondary" :disabled="!preview.can_import || previewing" @click="confirmOpen = true">确认导入…</StellaButton>
          </div>
        </template>
      </section>

      <!-- 3 进度：后端不给百分比，按阶段显示，时长不定 -->
      <section v-if="phase === 'running'" class="import__section" aria-live="polite">
        <h4 class="import__subtitle">正在导入到「{{ roleName(job?.target_role_id ?? targetRole) }}」</h4>
        <StellaSteps :active="stepIndex" :steps="RUN_STEPS" aria-label="导入进度" />
        <div class="import__progress">
          <StellaSpinner size="sm" />
          <span>{{ job ? `${STATUS_TEXT[job.status]}：${STAGE_TEXT[job.stage]}` : '正在提交' }}</span>
        </div>
        <p class="import__hint">所需时间取决于数据量。导入是原子的：中途失败会全量回滚。离开本页任务照常在后台进行，回来后接着显示。</p>
      </section>
      <StellaInlineError v-if="pollFailure" :error="pollFailure" :retry="resume" />

      <!-- 4 结果 -->
      <section v-if="phase === 'result' && job" class="import__section">
        <template v-if="job.status === 'succeeded' && job.rolled_back_at">
          <StellaAlert
            type="info"
            title="已撤销这次导入"
            :description="`${timeOf(job.rolled_back_at)} 删除了这次新增的 ${job.totals?.new ?? 0} 条记录。${dedupSentence}目标角色回到导入前的样子。`"
          />
          <StellaKeyValue :items="jobItems" :columns="2" />
        </template>
        <template v-else-if="job.status === 'succeeded'">
          <StellaAlert type="success" title="导入完成" :description="`已导入到「${roleName(job.target_role_id)}」，${timeOf(job.imported_at)} 完成。`" />
          <StellaKeyValue :items="resultItems" :columns="2" />
          <StellaTable v-if="jobTableRows.length" :data="jobTableRows" :columns="TABLE_COLUMNS" row-key="table" />
          <p class="import__hint">导入不会切换伴侣。到角色库切换到这个角色，或在顶栏查看它的记忆和社交。导入有误可以撤销。</p>
        </template>
        <template v-else>
          <StellaAlert
            type="error"
            :title="job.error?.reason_code === 'INTERRUPTED' ? '导入被中断，已全量回滚' : '导入失败，已全量回滚'"
            :description="`目标角色「${roleName(job.target_role_id)}」没有任何改动，源目录也没有被修改。`"
          />
          <StellaKeyValue :items="failureItems" :columns="1" />
        </template>
        <div class="import__actions">
          <StellaButton v-if="canRollback" variant="danger" @click="openRollback">撤销这次导入…</StellaButton>
          <StellaButton variant="secondary" @click="startOver">{{ job.status === 'succeeded' ? '再导入一个目录' : '重新开始' }}</StellaButton>
        </div>
      </section>
    </div>

    <StellaModal v-model:visible="confirmOpen" title="确认导入" width="520px">
      <div v-if="preview" class="import">
        <p class="import__text">从 <code>{{ previewedDir }}</code> 导入到角色「{{ roleName(preview.target_role_id) }}」：</p>
        <ul class="import__list">
          <li>新增 {{ preview.totals.new }} 条，分布在 {{ tableRows.filter(row => row.new > 0).length }} 张表；内容相同的 {{ preview.deduplicated_count }} 条跳过</li>
          <li>只进入这一个角色，不会复制到其它角色或范围</li>
          <li>中途遇到冲突，整个任务失败并全量回滚</li>
          <li>源目录不会被修改；不导入密钥和微信登录状态</li>
        </ul>
        <StellaCheckbox v-model="confirmChecked" :label="`我确认导入到「${roleName(preview.target_role_id)}」`" :disabled="committing" />
        <StellaInlineError v-if="commitFailure" :error="commitFailure" />
        <p v-if="commitFailure && reasonOf(commitFailure)" class="import__reason" role="alert">{{ reasonOf(commitFailure) }}</p>
      </div>
      <template #footer>
        <StellaButton variant="ghost" :disabled="committing" @click="confirmOpen = false">取消</StellaButton>
        <StellaButton variant="primary" :loading="committing" :disabled="!confirmChecked" @click="commit">开始导入</StellaButton>
      </template>
    </StellaModal>

    <StellaModal v-model:visible="rollbackOpen" title="撤销这次导入" width="520px">
      <div v-if="job" class="import">
        <p class="import__text">撤销导入到「{{ roleName(job.target_role_id) }}」的这一次（{{ timeOf(job.imported_at) }} 完成）：</p>
        <ul class="import__list">
          <li>删除这次新增的 {{ job.totals?.new ?? 0 }} 条记录</li>
          <li v-if="typeof job.deduplicated_count === 'number'">内容相同而跳过的 {{ job.deduplicated_count }} 条本来就在目标里，保留不动</li>
          <li v-else>内容相同而跳过的记录本来就在目标里，保留不动</li>
          <li>导入之后角色新产生的记忆不受影响；源目录不受影响</li>
        </ul>
        <StellaCheckbox v-model="rollbackChecked" label="我确认撤销，删除这次导入新增的记录" :disabled="rollingBack" />
        <StellaInlineError v-if="rollbackFailure" :error="rollbackFailure" />
        <p v-if="rollbackFailure && reasonOf(rollbackFailure)" class="import__reason" role="alert">{{ reasonOf(rollbackFailure) }}</p>
      </div>
      <template #footer>
        <StellaButton variant="ghost" :disabled="rollingBack" @click="rollbackOpen = false">取消</StellaButton>
        <StellaButton variant="danger" :loading="rollingBack" :disabled="!rollbackChecked" @click="rollback">撤销导入</StellaButton>
      </template>
    </StellaModal>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaCheckbox,
  StellaEmpty,
  StellaGlassCard,
  StellaInlineError,
  StellaInput,
  StellaKeyValue,
  StellaModal,
  StellaSelect,
  StellaSpinner,
  StellaSteps,
  StellaTable,
  type StellaKeyValueItem,
  type StellaOptionValue,
  type StellaTableColumn
} from '@/components/ui'
import {
  dataImportService,
  isAbsoluteSourceDir,
  tableLabel,
  type BlockingCode,
  type ImportJob,
  type ImportJobStage,
  type ImportJobStatus,
  type ImportPreview,
  type ScopeMapping,
  type TableConflict,
  type TableCounts,
  type TargetScope
} from '@/api/dataImport'
import { requestFailure, type RequestFailure } from '@/api/response'
import { ERROR_CODE_COPY } from '@/api/errors'
import { useRolesStore } from '@/stores/roles'
import { useCompanionStore } from '@/stores/companion'
import { pollJob } from '@/utils/jobs'
import { isTauri } from '@tauri-apps/api/core'
import { formatProjectDateTime } from '@/utils/time'

/**
 * 设置 → 数据 → 导入已有数据（v1.1 G5，N8 §7；V1.1-PLAN §6.5）。
 * 选源目录与目标角色 → 预览（scope 映射、按表计数、阻塞原因）→ 确认 → 进度 → 完成或回滚结果 → 可撤销。
 * job_id 写进 ?import=，刷新或离开后回来接着显示进度或结果。
 */
const TABLE_COLUMNS: StellaTableColumn[] = [
  { prop: 'label', label: '数据表', minWidth: 160 },
  { prop: 'table', label: '表名', minWidth: 200, mono: true },
  { prop: 'new', label: '新增', width: 96, align: 'right' },
  { prop: 'duplicate', label: '内容相同', width: 96, align: 'right' },
  { prop: 'conflict', label: '冲突', width: 96, align: 'right' }
]
const MAPPING_TEXT: Record<ScopeMapping, string> = {
  identity: '直接并入',
  confirmed: '已确认',
  required: '需要确认',
  not_importable: '不导入：看不出是私聊还是群聊',
  not_selected: '这次不导入'
}
const BLOCKING_TEXT: Record<BlockingCode, { title: string; description: string }> = {
  SCOPE_MAPPING_REQUIRED: {
    title: '有一批数据需要你确认并入',
    description: '这批数据的前缀不是 wechatauto。勾选上面每一行的确认，再点「按确认的结果重新预览」。'
  },
  NO_IMPORTABLE_SCOPE: {
    title: '没有可以导入的数据范围',
    description: '只认「前缀-private」和「前缀-group」两种范围。这个目录里的记录都不属于这两种。'
  },
  SOURCE_ROLE_EMPTY: {
    title: '源数据里没有属于这个角色的记录',
    description: '换一个要导入的角色，或换一个源目录后重新预览。'
  },
  CONFLICT: {
    title: '有冲突：这样导入会全量回滚',
    description: '目标角色里已有同一主键但内容不同的记录。导入按全部或全不进行，遇到冲突整个任务失败并回滚，目标角色不会有任何改动。先处理冲突，或换一个角色导入。'
  }
}
/** 后端 details.reason_code / job.error.reason_code 的中文 */
const REASONS: Record<string, string> = {
  SOURCE_PATH_INVALID: '请填写完整的绝对路径，例如 D:\\stella，路径里不能有「..」。',
  SOURCE_PATH_LINK: '不支持符号链接或 junction，请填写实际目录。',
  SOURCE_NOT_FOUND: '这个目录不存在。',
  SOURCE_IS_DATA_DIR: '不能从当前桌面版自己的数据目录导入。',
  SOURCE_IS_INSTALL_DIR: '不能从安装目录导入。',
  SOURCE_FORMAT_INVALID: '目录里没有 stella.sqlite3，不是 Stella 数据目录。',
  SOURCE_LOCKED: '这个目录正被另一个 Stella 进程使用。先关掉命令行版 Stella 再预览。',
  SOURCE_SCHEMA_INVALID: '源数据库的结构认不出来，或者升级到当前版本时失败。',
  SOURCE_CHANGED: '预览之后源目录有改动，需要重新预览。',
  SCOPE_MAPPING_INVALID: '并入的数据不对：一次只能并入一批私聊和一批群聊，不能有两批同类的。',
  TARGET_ROLE_NOT_FOUND: '找不到这个角色，或者它不能导入。',
  PREVIEW_NOT_FOUND: '这次预览已经用过或超过 30 分钟失效，请重新预览。',
  SOURCE_CONFIRMATION_MISMATCH: '确认的目录和预览的目录不一致，请重新预览。',
  PREVIEW_BLOCKED: '这次预览还有没解决的问题，不能导入。',
  LIFECYCLE_TASK_RUNNING: '正在重启或切换伴侣，等它结束后再试。',
  IMPORT_RUNNING: '已经有一个导入在进行，等它结束后再试。',
  ROW_CONFLICT: '目标里已有同一主键但内容不同的记录。',
  UNIQUE_CONFLICT: '目标里已有另一条记录占用了同一个唯一键（例如事件的去重键）。',
  IMPORT_FAILED: '导入过程中出错。',
  INTERRUPTED: '导入进行中程序被关闭了。',
  JOB_NOT_ROLLBACKABLE: '这次导入没有成功，或者已经撤销过，不能再撤销。',
  AUDIT_MISSING: '找不到这次导入的记录，不能撤销。'
}
const STATUS_TEXT: Record<ImportJobStatus, string> = { pending: '等待开始', running: '进行中', succeeded: '已完成', failed: '失败' }
const STAGE_TEXT: Record<ImportJobStage, string> = {
  queued: '排队中', validating: '正在核对源目录', importing: '正在导入', completed: '已完成', failed: '已停止'
}
const RUN_STEPS = [{ title: '排队' }, { title: '核对源目录', description: '确认预览后没有改动' }, { title: '导入', description: '一个事务内完成' }]
const STEP_OF: Record<ImportJobStage, number> = { queued: 0, validating: 1, importing: 2, completed: 3, failed: 2 }

const route = useRoute()
const router = useRouter()
const rolesStore = useRolesStore()
const companionStore = useCompanionStore()

type Phase = 'form' | 'preview' | 'running' | 'result'
const phase = ref<Phase>('form')
const sourceDir = ref('')
const targetRole = ref<StellaOptionValue | undefined>(undefined)
const preview = ref<ImportPreview | null>(null)
/** 预览时用的目录；预览响应里没有 source_dir，提交时原样作为 confirm_source_dir */
const previewedDir = ref('')
const previewing = ref(false)
const previewFailure = ref<RequestFailure | null>(null)
const mappingDraft = reactive<Record<string, boolean>>({})
const confirmOpen = ref(false)
const confirmChecked = ref(false)
const committing = ref(false)
const commitFailure = ref<RequestFailure | null>(null)
const job = ref<ImportJob | null>(null)
const pollFailure = ref<RequestFailure | null>(null)
const rollbackOpen = ref(false)
const rollbackChecked = ref(false)
const rollingBack = ref(false)
const rollbackFailure = ref<RequestFailure | null>(null)
let pollAbort: AbortController | null = null

/**
 * 选文件夹只在桌面宿主里可用（@tauri-apps/plugin-dialog，权限只开 dialog:allow-open）；
 * 浏览器和 fixture 环境不显示「浏览…」，只能粘贴路径。插件按需加载，不进浏览器首屏。
 */
const canBrowse = isTauri()
const browsing = ref(false)
const browseFailure = ref<RequestFailure | null>(null)

async function browse() {
  browsing.value = true
  browseFailure.value = null
  try {
    const { open } = await import('@tauri-apps/plugin-dialog')
    const picked = await open({ directory: true, multiple: false, title: '选择要导入的 Stella 数据目录' })
    // 用户取消时返回 null，保持原来的输入
    if (typeof picked === 'string' && picked) sourceDir.value = picked
  } catch (error) {
    browseFailure.value = requestFailure(Object.assign(new Error(`打开选择文件夹对话框失败：${error instanceof Error ? error.message : String(error)}`), { code: 'DIALOG_UNAVAILABLE' }))
  } finally {
    browsing.value = false
  }
}

const locked = computed(() => phase.value === 'running' || previewing.value)
const pathError = computed(() => (sourceDir.value.trim() && !isAbsoluteSourceDir(sourceDir.value) ? '请填写绝对路径，例如 D:\\stella' : ''))
const canPreview = computed(() => Boolean(sourceDir.value.trim()) && !pathError.value && Boolean(targetRole.value))

/** 可导入的角色：已删除保留数据的和草稿不行 */
const roleOptions = computed(() => rolesStore.items
  .filter(role => role.status !== 'retained' && role.status !== 'draft')
  .map(role => ({ label: `${role.name}（${role.role_id}）`, value: role.role_id })))
const roleName = (id: string | StellaOptionValue | null | undefined) => rolesStore.byId.get(String(id))?.name ?? String(id ?? '')

/** 目标角色默认使用当前运行的伴侣；没有运行角色时要求用户明确选择。 */
watch(() => rolesStore.items, items => {
  if (targetRole.value) return
  const preferred = items.find(role => role.status === 'active')
  if (preferred) targetRole.value = preferred.role_id
}, { immediate: true })

// 改了源目录或角色，旧预览作废
watch([sourceDir, targetRole], () => {
  if (phase.value === 'preview') {
    preview.value = null
    phase.value = 'form'
  }
})

function reasonOf(failure: RequestFailure | null) {
  const reason = failure?.details?.reason_code
  if (typeof reason !== 'string') return ''
  const table = failure?.details?.table
  return (REASONS[reason] ?? '') + (typeof table === 'string' ? `（${tableLabel(table)}）` : '')
}

const hasRequired = computed(() => Boolean(preview.value?.scopes.some(row => row.mapping === 'required')))
const mappingComplete = computed(() => Boolean(preview.value?.scopes
  .filter(row => row.mapping === 'required')
  .every(row => mappingDraft[row.source_scope])))

const kindText = (kind: 'private' | 'group' | null) => (kind === 'private' ? '私聊' : kind === 'group' ? '群聊' : '未知')
const conflictText = (conflicts: TableConflict[] | null | undefined) =>
  (conflicts ?? []).map(item => `${tableLabel(item.table)} ${item.count} 条`).join('，')
function timeOf(value: string | null | undefined) {
  return value ? formatProjectDateTime(new Date(value), { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }) : '—'
}
function blockingDescription(code: BlockingCode) {
  const text = BLOCKING_TEXT[code]?.description ?? ''
  if (code === 'CONFLICT' && preview.value?.conflicts.length) return `${text}（${conflictText(preview.value.conflicts)}）`
  if (code === 'SOURCE_ROLE_EMPTY' && preview.value) return `源数据里没有属于「${roleName(preview.value.target_role_id)}」的记录。${text}`
  return text
}

const withLabels = (rows: (TableCounts & { table: string })[]) =>
  rows.filter(row => row.new || row.duplicate || row.conflict).map(row => ({ ...row, label: tableLabel(row.table) }))
const tableRows = computed(() => withLabels(preview.value?.tables ?? []))
const emptyTableCount = computed(() => (preview.value?.tables.length ?? 0) - tableRows.value.length)
const jobTableRows = computed(() => withLabels(Object.entries(job.value?.counts ?? {}).map(([table, counts]) => ({ table, ...counts }))))

const rolesText = computed(() => {
  const p = preview.value
  if (!p?.roles.length) return ''
  const parts = p.roles.map(item => `${item.role_id ? roleName(item.role_id) : '未归属'} ${item.rows} 行`)
  return `已对应的范围里，记录分属：${parts.join('、')}。只导入属于「${roleName(p.target_role_id)}」的记录（没有归属的记忆一起导入），其它角色的不导入。`
})

const summaryItems = computed<StellaKeyValueItem[]>(() => {
  const p = preview.value
  if (!p) return []
  return [
    { label: '源目录', value: previewedDir.value, mono: true },
    { label: '目标角色', value: `${roleName(p.target_role_id)}（${p.target_role_id}）` },
    { label: '源目录版本', value: p.source_revision.slice(0, 12), mono: true },
    { label: '新增', value: `${p.totals.new} 条` },
    { label: '内容相同、将跳过', value: `${p.deduplicated_count} 条` },
    { label: '冲突', value: p.totals.conflict ? `${p.totals.conflict} 条` : '没有' }
  ]
})
const dedupItem = computed<StellaKeyValueItem[]>(() => {
  const count = job.value?.deduplicated_count
  return typeof count === 'number' ? [{ label: '跳过（内容相同）', value: `${count} 条` }] : []
})
const dedupSentence = computed(() => {
  const count = job.value?.deduplicated_count
  return typeof count === 'number' ? `内容相同而跳过的 ${count} 条本来就在目标里，保留不动。` : '内容相同而跳过的记录保留不动。'
})
const resultItems = computed<StellaKeyValueItem[]>(() => {
  const j = job.value
  if (!j) return []
  return [
    { label: '新增', value: `${j.totals?.new ?? 0} 条` },
    ...dedupItem.value,
    { label: '源目录版本', value: j.source_revision?.slice(0, 12) ?? null, mono: true },
    { label: '任务', value: j.job_id, mono: true, copyable: true }
  ]
})
const jobItems = computed<StellaKeyValueItem[]>(() => {
  const j = job.value
  if (!j) return []
  return [
    { label: '导入完成', value: timeOf(j.imported_at) },
    { label: '撤销', value: timeOf(j.rolled_back_at) },
    { label: '任务', value: j.job_id, mono: true, copyable: true }
  ]
})
const failureItems = computed<StellaKeyValueItem[]>(() => {
  const j = job.value
  if (!j) return []
  const reason = j.error ? REASONS[j.error.reason_code] ?? ERROR_CODE_COPY[j.error.code]?.message ?? j.error.code : STAGE_TEXT[j.stage]
  return [
    { label: '原因', value: reason },
    ...(j.conflicts?.length ? [{ label: '冲突', value: conflictText(j.conflicts) }] : []),
    { label: '错误码', value: j.error ? `${j.error.code} / ${j.error.reason_code}` : null, mono: true },
    { label: '任务', value: j.job_id, mono: true, copyable: true }
  ]
})
const stepIndex = computed(() => (job.value ? STEP_OF[job.value.stage] : 0))
const canRollback = computed(() => job.value?.status === 'succeeded' && !job.value.rolled_back_at)

async function runPreview(withMapping = false) {
  if (!targetRole.value) return
  previewing.value = true
  previewFailure.value = null
  const dir = sourceDir.value.trim()
  try {
    // 重新预览时带上已确认的映射；D24 §8 起私聊、群聊都并入 wechatauto
    const mapping: Record<string, TargetScope> = {}
    if (withMapping && preview.value) {
      for (const row of preview.value.scopes) {
        if ((row.mapping === 'required' || row.mapping === 'confirmed') && row.target_scope && mappingDraft[row.source_scope]) {
          mapping[row.source_scope] = row.target_scope
        }
      }
    }
    const result = await dataImportService.preview({
      source_dir: dir,
      format: 'stella-v1',
      target_role_id: String(targetRole.value),
      ...(Object.keys(mapping).length ? { scope_mapping: mapping } : {})
    })
    preview.value = result
    previewedDir.value = dir
    if (!withMapping) for (const key of Object.keys(mappingDraft)) delete mappingDraft[key]
    for (const row of result.scopes) if (row.mapping === 'confirmed') mappingDraft[row.source_scope] = true
    phase.value = 'preview'
    confirmChecked.value = false
  } catch (error) {
    previewFailure.value = requestFailure(error)
  } finally {
    previewing.value = false
  }
}

async function commit() {
  if (!preview.value) return
  committing.value = true
  commitFailure.value = null
  try {
    const accepted = await dataImportService.commit(preview.value, previewedDir.value)
    confirmOpen.value = false
    job.value = null
    await router.replace({ query: { ...route.query, import: accepted.job_id } })
    void follow(accepted.job_id)
  } catch (error) {
    commitFailure.value = requestFailure(error)
  } finally {
    committing.value = false
  }
}

async function follow(jobId: string) {
  pollAbort?.abort()
  const controller = (pollAbort = new AbortController())
  phase.value = 'running'
  pollFailure.value = null
  try {
    const final = await pollJob(signal => dataImportService.getJob(jobId, signal), {
      intervalMs: 500,
      maxIntervalMs: 2000,
      timeoutMs: 30 * 60 * 1000,
      signal: controller.signal,
      onProgress: state => { job.value = state as ImportJob }
    })
    job.value = final as ImportJob
    phase.value = 'result'
    // 导入会给目标角色登记新的数据范围（如 wechatauto-private），顶栏切换器要马上能看到
    if (job.value.status === 'succeeded') void companionStore.load()
  } catch (error) {
    if (controller.signal.aborted) return
    pollFailure.value = requestFailure(error)
  }
}

function resume() {
  const id = route.query.import
  if (typeof id === 'string' && id) void follow(id)
}

function openRollback() {
  rollbackChecked.value = false
  rollbackFailure.value = null
  rollbackOpen.value = true
}

async function rollback() {
  if (!job.value) return
  const jobId = job.value.job_id
  rollingBack.value = true
  rollbackFailure.value = null
  try {
    job.value = await dataImportService.rollback(jobId)
    rollbackOpen.value = false
    void companionStore.load()
  } catch (error) {
    rollbackFailure.value = requestFailure(error)
    // 已在别处撤销过等情况：重新读一次 job，让页面显示真实状态
    if (rollbackFailure.value.details?.reason_code === 'JOB_NOT_ROLLBACKABLE') await refreshJob(jobId)
  } finally {
    rollingBack.value = false
  }
}

async function refreshJob(jobId: string) {
  try {
    job.value = await dataImportService.getJob(jobId)
  } catch (error) {
    pollFailure.value = requestFailure(error)
  }
}

function startOver() {
  pollAbort?.abort()
  preview.value = null
  job.value = null
  previewFailure.value = null
  pollFailure.value = null
  phase.value = 'form'
  const { import: _drop, ...rest } = route.query
  void router.replace({ query: rest })
}

onMounted(() => {
  rolesStore.ensureLoaded()
  resume()
})
onBeforeUnmount(() => pollAbort?.abort())
</script>

<style scoped>
.import {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.import__text {
  margin: 0;
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.import__form {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: var(--spacing-md);
}

.import__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.import__path {
  display: flex;
  gap: var(--spacing-sm);
}

.import__path-input {
  flex: 1;
  min-width: 0;
}

.import__label {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.import__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.import__reason {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-error);
}

.import__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}

.import__section {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--color-border-light);
}

.import__subtitle {
  margin: 0;
  font-size: var(--font-size-h4);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.import__block {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.import__rows,
.import__list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.import__rows {
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
}

.import__list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding-left: var(--spacing-lg);
  list-style: disc;
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}

.import__row {
  display: grid;
  grid-template-columns: minmax(160px, 1fr) auto minmax(240px, 2fr) auto;
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
}

.import__row + .import__row {
  border-top: 1px solid var(--color-border-light);
}

.import__scope code,
.import__text code {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
}

.import__target {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.import__target code {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
}

.import__muted,
.import__arrow,
.import__count {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.import__progress {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: var(--font-size-body);
  color: var(--color-text-primary);
}

@media (max-width: 720px) {
  .import__form,
  .import__row {
    grid-template-columns: 1fr;
  }
}
</style>
