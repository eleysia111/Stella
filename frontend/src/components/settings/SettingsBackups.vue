<template>
  <StellaGlassCard title="数据与备份" padding="lg">
    <template #header>
      <div class="backups__header">
        <div>
          <h3 class="backups__title">数据与备份</h3>
          <p class="backups__hint">备份是本地 SQLite 数据库的完整快照，包含全部记忆和联系人。</p>
        </div>
        <StellaButton variant="primary" :loading="creating" :disabled="busy && !creating" @click="create">立即备份</StellaButton>
      </div>
    </template>

    <StellaInlineError v-if="actionError" :error="actionError" />
    <StellaInlineError v-if="loadError" :error="loadError" :retry="load" />
    <StellaTable
      v-else
      :data="rows"
      :columns="COLUMNS"
      :loading="loading"
      row-key="backup_id"
      empty-text="还没有备份"
    >
      <template #cell-time="{ row }">
        <span class="backups__time">{{ row.time }}</span>
      </template>
      <template #cell-kind="{ row }">
        <StellaBadge v-if="row.kindText" tone="neutral" :text="row.kindText" />
        <span v-else class="backups__muted">—</span>
      </template>
      <template #cell-actions="{ row }">
        <div class="backups__actions">
          <StellaButton
            size="sm"
            :loading="restoringId === row.backup_id"
            :disabled="busy && restoringId !== row.backup_id"
            @click="restore(String(row.backup_id))"
          >
            恢复
          </StellaButton>
          <StellaPopconfirm title="删除这份备份？删除后无法找回。" danger confirm-text="删除" @confirm="remove(String(row.backup_id))">
            <StellaButton size="sm" variant="text" :disabled="busy" :loading="deletingId === row.backup_id">删除</StellaButton>
          </StellaPopconfirm>
        </div>
      </template>
    </StellaTable>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  StellaBadge,
  StellaButton,
  StellaGlassCard,
  StellaInlineError,
  StellaPopconfirm,
  StellaTable,
  feedback,
  type StellaTableColumn
} from '@/components/ui'
import { BACKUP_KIND_LABELS, backupService, type Backup } from '@/api/backup'
import { requestFailure, type RequestFailure } from '@/api/response'
import { useSystemStore } from '@/stores/system'
import { formatProjectDateTime } from '@/utils/time'

const COLUMNS: StellaTableColumn[] = [
  { prop: 'time', label: '时间', minWidth: 180 },
  { prop: 'size', label: '大小', width: 110, align: 'right' },
  { prop: 'kind', label: '类型', width: 120 },
  { prop: 'notes', label: '备注', minWidth: 160, ellipsis: true },
  { prop: 'actions', label: '操作', width: 160 }
]

const systemStore = useSystemStore()
const backups = ref<Backup[]>([])
const loading = ref(false)
const loadError = ref<RequestFailure | null>(null)
const actionError = ref<RequestFailure | null>(null)
const creating = ref(false)
const restoringId = ref<string | null>(null)
const deletingId = ref<string | null>(null)

/** 恢复期间后端进入维护窗口，其他备份操作一律等它结束 */
const busy = computed(() => creating.value || restoringId.value !== null || deletingId.value !== null)

function formatBytes(bytes: number | null) {
  if (bytes === null) return '—'
  if (bytes < 1024) return `${bytes} B`
  const units = ['KB', 'MB', 'GB']
  let value = bytes / 1024
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit++
  }
  return `${value.toFixed(1)} ${units[unit]}`
}

function formatTime(value: string | null) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : formatProjectDateTime(date)
}

/** StellaTable 的行是 Record<string, unknown>；操作按 backup_id 回查原始条目 */
type BackupRow = Record<string, unknown> & { backup_id: string; time: string; size: string; kindText: string; notes: string }

const rows = computed<BackupRow[]>(() =>
  backups.value.map(item => ({
    ...item,
    time: formatTime(item.timestamp),
    size: formatBytes(item.backup_size_bytes),
    kindText: item.kind ? BACKUP_KIND_LABELS[item.kind] : '',
    notes: item.notes ?? '—'
  }))
)

async function load() {
  loading.value = true
  try {
    backups.value = await backupService.listBackups()
    loadError.value = null
  } catch (error) {
    loadError.value = requestFailure(error)
  } finally {
    loading.value = false
  }
}

async function create() {
  creating.value = true
  actionError.value = null
  try {
    await backupService.createBackup()
    feedback.success('备份完成')
    await Promise.all([load(), systemStore.fetchState()])
  } catch (error) {
    actionError.value = requestFailure(error)
  } finally {
    creating.value = false
  }
}

async function restore(backupId: string) {
  const row = backups.value.find(item => item.backup_id === backupId)
  if (!row) return
  const confirmed = await feedback.confirm({
    title: `恢复 ${formatTime(row.timestamp)} 的备份`,
    message: '恢复会用这份备份覆盖当前全部记忆和联系人。恢复前会自动保存一份回滚快照。',
    danger: true,
    confirmText: '恢复'
  })
  if (!confirmed) return
  restoringId.value = row.backup_id
  actionError.value = null
  try {
    const result = await backupService.restoreBackup(row.backup_id)
    feedback.success(result.rollback_backup_id ? '已恢复。恢复前的数据已存为「回滚快照」' : '已恢复')
    await Promise.all([load(), systemStore.refresh()])
  } catch (error) {
    actionError.value = requestFailure(error)
  } finally {
    restoringId.value = null
  }
}

async function remove(backupId: string) {
  deletingId.value = backupId
  actionError.value = null
  try {
    await backupService.deleteBackup(backupId)
    feedback.success('备份已删除')
    await load()
  } catch (error) {
    actionError.value = requestFailure(error)
  } finally {
    deletingId.value = null
  }
}

onMounted(load)
</script>

<style scoped>
.backups__header {
  flex: 1;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-lg);
}

.backups__title {
  margin: 0;
  font-size: var(--font-size-h4);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.backups__hint {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.backups__time {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-code);
}

.backups__muted {
  color: var(--color-text-tertiary);
}

.backups__actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}
</style>
