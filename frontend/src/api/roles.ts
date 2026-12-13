/**
 * 角色 API：角色上下文（B1）与角色注册表、切换伴侣（N2）。
 * 契约：docs/N2-ROLE-ISOLATION-AND-SWITCH-CONTRACT.md（2026-11-09 验收，分支 codex/backend-n2-role-isolation-contract）。
 *
 * 注册表（GET /roles）列的是角色包；上下文（GET /roles/contexts）列的是有数据绑定的角色。
 * 两者不能互相代替：从未启用过的角色在注册表里，但没有上下文绑定。
 */

import { apiClient } from './client'
import { API_ENDPOINTS } from './endpoints'
import { Envelope, unwrap } from './response'
import { fetchApiBlob } from './transport'
import type { JobAccepted } from './system'

/** D24 §7.5：前端上下文只用 role_id；后端仍会带范围列表（固定为 wechatauto），前端不读 */
export interface RoleContextBinding {
  role_id: string
}

export interface RoleContextsResponse {
  items: RoleContextBinding[]
  /** 返工文档 N2 新增：运行中的伴侣。后端交付前没有这个字段 */
  active_role_id?: string | null
}

export interface RoleContextsSnapshot {
  items: RoleContextBinding[]
  /**
   * 运行中的伴侣：字符串 = 后端给出的 role_id；null = 后端明确表示没有运行中的伴侣；
   * undefined = 后端还没提供该字段（N2 未交付），界面必须显示「未知」，不能拿查看中的角色顶替。
   */
  activeRoleId: string | null | undefined
}

export type RoleSource = 'bundled' | 'imported' | 'created'
export type RoleStatus = 'active' | 'inactive' | 'draft' | 'blocked' | 'retained'

/** 契约 §7：能定位时带 line / column / field，不能定位时为 null */
export interface RoleValidationIssue {
  code: string
  path: string
  message: string
  line?: number | null
  column?: number | null
  field?: string | null
}

export interface RoleAssetRef {
  url: string
  updated_at: string | null
}

export interface RegistryRole {
  role_id: string
  name: string
  version: string
  author: string
  description: string
  source: RoleSource
  status: RoleStatus
  editable: boolean
  package_available: boolean
  data_state: 'available' | 'retained_locked'
  validation_issues: RoleValidationIssue[]
  pending_restart: boolean
  assets?: { avatar: RoleAssetRef | null; illustration: RoleAssetRef | null }
}

export interface RoleRegistry {
  items: RegistryRole[]
  total: number
  active_role_id: string | null
}

export type DeletePolicy = 'preserve' | 'purge'

export interface DeleteRoleResult {
  role_id: string
  package_deleted: boolean
  data_retained: boolean
  role_id_reserved: boolean
  data_purged?: boolean
}

/**
 * 导入结果。契约只写了恢复时的响应；普通导入返回注册表条目与文件数是前端 F9 的补充需求
 * （见返工文档 N2「前端 F9 补充」），缺字段时界面显示「—」。
 */
export interface ImportRoleResult {
  role?: RegistryRole
  role_id?: string
  status?: RoleStatus
  package_restored?: boolean
  data_retained?: boolean
  file_count?: number
  /** D30 §4.3：包里带了 stickers/ 时的结果；没带为 null */
  stickers?: { imported: number; duplicate: number; skipped: number } | null
  details?: { warnings?: ImportWarning[] }
}

/** D30：STICKERS_NOT_IMPORTED（角色已导入、表情没写成功）、STICKER_SKIPPED（坏图跳过） */
export interface ImportWarning {
  code: string
  message?: string
  count?: number
}

export interface ImportOptions {
  /** 契约 §7：恢复保留数据必须同时给出 confirm_role_id */
  restoreRetainedData?: boolean
  confirmRoleId?: string
}

/**
 * 前端先校验的大小上限（规划 §5.3）；后端仍会独立校验。
 * D30 §3：带表情包的角色包最大 450 MB；不带表情的包后端仍按 10 MB 拒收。
 */
export const ROLE_PACKAGE_MAX_BYTES = 450 * 1024 * 1024
/** 导入角色包的请求时限：后端要把整包写盘、逐张校验表情再写入 */
export const ROLE_PACKAGE_IMPORT_TIMEOUT_MS = 10 * 60 * 1000

/**
 * 角色包后缀（F-V8，V1.0.1 审计 §1.7，后端 V1-B3）：导出只用 .sor；
 * 导入同时接受 .sor 与旧的 .stella（已经导出的包不变成废文件），以及 .zip。
 */
export const ROLE_PACKAGE_EXT = '.sor'
export const ROLE_PACKAGE_ACCEPT = '.sor,.stella,.zip'

/** 注册表一次取完：角色数量很少，分页只为遵守契约上限 */
const REGISTRY_PAGE_SIZE = 100

class RolesService {
  /**
   * 获取已注册的角色（D24 起每个角色只绑定 wechatauto，前端不关心范围）
   * 用于构造角色切换器下拉列表
   */
  async getContexts(signal?: AbortSignal): Promise<RoleContextBinding[]> {
    const response = await apiClient.get<Envelope<RoleContextsResponse>>(
      API_ENDPOINTS.rolesContexts,
      { signal }
    )
    return unwrap(response).items
  }

  /** 同 getContexts，另带运行中的伴侣（N2） */
  async getContextsSnapshot(signal?: AbortSignal): Promise<RoleContextsSnapshot> {
    const response = await apiClient.get<Envelope<RoleContextsResponse>>(
      API_ENDPOINTS.rolesContexts,
      { signal }
    )
    const data = unwrap(response)
    return {
      items: data.items,
      activeRoleId: 'active_role_id' in data ? data.active_role_id ?? null : undefined
    }
  }

  async listRegistry(signal?: AbortSignal): Promise<RoleRegistry> {
    const data = unwrap(await apiClient.get<Envelope<RoleRegistry>>(API_ENDPOINTS.rolesList, {
      params: { page: 1, pageSize: REGISTRY_PAGE_SIZE },
      signal
    }))
    return { items: data.items ?? [], total: data.total ?? data.items?.length ?? 0, active_role_id: data.active_role_id ?? null }
  }

  /** 202 + job_id；进度用 systemService.getJob 轮询（与 N5 重启共用任务接口） */
  async activate(roleId: string): Promise<JobAccepted> {
    return unwrap(await apiClient.post<Envelope<JobAccepted>>(API_ENDPOINTS.rolesActivate(encodeURIComponent(roleId))))
  }

  /** 契约 §8：默认 preserve；purge 必须带 confirm_role_id。删除 draft 时后端忽略 data_policy */
  async deleteRole(roleId: string, policy: DeletePolicy = 'preserve', confirmRoleId?: string): Promise<DeleteRoleResult> {
    const params: Record<string, string> = { data_policy: policy }
    if (policy === 'purge' && confirmRoleId !== undefined) params.confirm_role_id = confirmRoleId
    return unwrap(await apiClient.delete<Envelope<DeleteRoleResult>>(
      API_ENDPOINTS.rolesDelete(encodeURIComponent(roleId)),
      { params }
    ))
  }

  /** multipart 上传，包内容只由后端解析与校验 */
  async importPackage(file: File, options: ImportOptions = {}): Promise<ImportRoleResult> {
    const form = new FormData()
    form.append('file', file)
    if (options.restoreRetainedData) {
      form.append('restore_retained_data', 'true')
      form.append('confirm_role_id', options.confirmRoleId ?? '')
    }
    // 客户端默认 Content-Type 是 JSON，axios 会把 FormData 转成 JSON 发出去；这里显式声明 multipart，边界由浏览器补上
    return unwrap(await apiClient.post<Envelope<ImportRoleResult>>(API_ENDPOINTS.rolesImport, form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      // D30：带表情包的角色包可达 450 MB，实测 218 MB 要 12 秒，慢盘会超过默认的 30 秒
      timeout: ROLE_PACKAGE_IMPORT_TIMEOUT_MS
    }))
  }

  /**
   * 带鉴权头下载，文件名取 Content-Disposition（规划 §5.3）。
   * D30 §2：includeStickers 时带上表情包；损坏跳过的张数在响应头 X-Stella-Stickers-Skipped。
   */
  async exportPackage(role: Pick<RegistryRole, 'role_id' | 'version'>, options: { includeStickers?: boolean } = {}) {
    const path = API_ENDPOINTS.rolesExport(encodeURIComponent(role.role_id))
    const { blob, filename, headers } = await fetchApiBlob(options.includeStickers ? `${path}?include_stickers=true` : path)
    const skipped = Number(headers?.get('x-stella-stickers-skipped') ?? 0)
    return {
      blob,
      filename: filename ?? `${role.role_id}-${role.version}${ROLE_PACKAGE_EXT}`,
      stickersSkipped: Number.isFinite(skipped) ? skipped : 0
    }
  }
}

export const rolesService = new RolesService()
