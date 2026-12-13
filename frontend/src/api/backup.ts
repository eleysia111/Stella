/**
 * 备份管理 API 服务
 *
 * 形状以现有后端 routes/backups.py 为准：`backup_id`、`timestamp`、`backup_size_bytes`、`notes`；
 * `kind` 是前端 F8 补充（返工文档 N6 段落），后端没给时界面显示「—」，不猜类型。
 * 旧代码按 `id / created_at / size_bytes` 读，与后端不符，已改。
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, unwrap } from './response'

export type BackupKind = 'manual' | 'auto' | 'rollback'

export const BACKUP_KIND_LABELS: Record<BackupKind, string> = {
  manual: '手动',
  auto: '自动',
  rollback: '回滚快照'
}

export interface Backup {
  backup_id: string
  timestamp: string | null
  backup_size_bytes: number | null
  notes: string | null
  kind: BackupKind | null
}

export interface BackupCreateResponse {
  backup_id: string
  timestamp: string | null
  backup_size_bytes: number | null
}

export interface BackupRestoreResponse {
  backup_id: string
  restored: boolean
  /** 恢复前自动保存的回滚快照 */
  rollback_backup_id: string | null
}

const KINDS: BackupKind[] = ['manual', 'auto', 'rollback']

export function parseBackup(value: unknown): Backup | null {
  const item = value as Record<string, unknown> | null
  if (!item || typeof item !== 'object' || typeof item.backup_id !== 'string') return null
  return {
    backup_id: item.backup_id,
    timestamp: typeof item.timestamp === 'string' ? item.timestamp : null,
    backup_size_bytes: typeof item.backup_size_bytes === 'number' ? item.backup_size_bytes : null,
    notes: typeof item.notes === 'string' && item.notes ? item.notes : null,
    kind: KINDS.includes(item.kind as BackupKind) ? (item.kind as BackupKind) : null
  }
}

class BackupService {
  /** 创建新备份 */
  async createBackup(): Promise<BackupCreateResponse> {
    const data = unwrap(await apiClient.post<Envelope<Record<string, unknown>>>(API_ENDPOINTS.backupCreate))
    const parsed = parseBackup(data)
    if (!parsed) throw new Error('备份接口没有返回 backup_id')
    return { backup_id: parsed.backup_id, timestamp: parsed.timestamp, backup_size_bytes: parsed.backup_size_bytes }
  }

  /** 获取备份列表；失败照常抛出，不再用 null 冒充「没有备份」 */
  async listBackups(signal?: AbortSignal): Promise<Backup[]> {
    const data = unwrap(await apiClient.get<Envelope<{ backups?: unknown[] }>>(API_ENDPOINTS.backupList, { signal }))
    return (Array.isArray(data.backups) ? data.backups : []).map(parseBackup).filter((item): item is Backup => item !== null)
  }

  /** 恢复备份（后端会先自动保存一份回滚快照） */
  async restoreBackup(backupId: string): Promise<BackupRestoreResponse> {
    const data = unwrap(await apiClient.post<Envelope<Record<string, unknown>>>(
      API_ENDPOINTS.backupRestore(encodeURIComponent(backupId))
    ))
    return {
      backup_id: typeof data.backup_id === 'string' ? data.backup_id : backupId,
      restored: data.restored === true,
      rollback_backup_id: typeof data.rollback_backup_id === 'string' ? data.rollback_backup_id : null
    }
  }

  /** 删除备份 */
  async deleteBackup(backupId: string) {
    return unwrap(await apiClient.delete<Envelope<{ deleted: boolean }>>(
      API_ENDPOINTS.backupDelete(encodeURIComponent(backupId))
    ))
  }
}

export const backupService = new BackupService()
