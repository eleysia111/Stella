/**
 * 角色工作室与新建向导的 API（F10 / F11）。
 * 契约：docs/ROLE-STUDIO-API-CONTRACT.md（后端分支 codex/backend-wave4-drafts-ai，R9 / N4 / R12 / N3 / R11）。
 *
 * 三类可编辑文档的差别：
 * - 人设（字段 text）与说话方式（字段 content）带 sha256 版本，保存时版本不符返回 409
 * - 世界文件没有版本字段；只能读写角色包里已有的文件
 * 所有保存都返回后端给的 applied / requires_restart，前端照实显示，不自己推断。
 */

import { apiClient } from './client'
import { Envelope, unwrap } from './response'
import type { RegistryRole } from './roles'
import { streamAiCompletion, type AiCandidate } from '@/utils/aiStream'

/** 校验诊断：行列从 1 开始；无法定位时为 null（契约「版本、校验与保存」） */
export interface DocIssue {
  file: string
  line: number | null
  column: number | null
  severity: 'error' | 'warning'
  code: string
  message: string
}

export interface ValidationResult {
  valid: boolean
  errors: DocIssue[]
  warnings: DocIssue[]
}

export interface StrictValidationResult extends ValidationResult {
  statistics?: Record<string, number>
}

export interface SaveOutcome {
  applied: boolean
  requires_restart: boolean
  /** 内容与已保存的相同，没有产生新的待应用修改 */
  unchanged?: boolean
}

/** 人设与说话方式在前端统一成 { content, version }；字段名的差别只在这一层处理 */
export type VersionedDocKind = 'persona' | 'speaking-style'

export interface VersionedDoc {
  content: string
  version: string
  last_modified: string | null
}

export interface WorldDoc {
  content: string
  last_modified: string | null
}

export interface RoleDetail extends RegistryRole {
  /**
   * 这个角色包里可以编辑的世界文件。契约没有列出世界文件的接口，这是前端 F10 的补充需求
   * （返工文档 N4）；后端没给时为 undefined，页面说明清单读不到，不猜文件名。
   */
  world_files?: string[]
  /**
   * G40（D29 §5）：数据角色 persona/voice.yaml 的版本。1 才显示「升级说话方式」；
   * 内置角色、没有这个文件、读不了时为 null；旧后端没有这个字段。
   */
  voice_schema?: 1 | 2 | null
}

/** K66 预览里一边的说话方式；voice 是 voice.yaml 的内容，rules 是 rules.yaml 里的规则 */
export interface VoiceUpgradeSide {
  rules: unknown
  voice: Record<string, unknown>
  /** 用这份文件拼出来的提示词样本（旧：亲近；新：恋人 + 别扭） */
  assembled_prompt_sample: string
}

export interface VoiceUpgradePreview {
  preview_token: string
  source_revision: string
  /** 600 秒内确认有效 */
  expires_in_seconds: number
  saved: false
  provider_id: string
  model: string
  preview: {
    old: VoiceUpgradeSide
    new: VoiceUpgradeSide & {
      speaking_style: Record<string, unknown>
      /** 人设开头的旧模板换成了新模板（D29 §10.2） */
      prompt_opener_replaced: boolean
    }
  }
}

export interface VoiceUpgradeResult {
  upgraded: true
  backup_id: string
  /** 升级前整个角色包的 zip 备份 */
  backup_path: string
  source_revision: string
  pending_revision: string | null
  requires_restart: boolean
  saved: true
}

export type AssetType = 'avatar' | 'illustration'

export interface AssetUploadResult {
  role_id: string
  type: AssetType
  url: string
  content_type: string
  updated_at: string
}

export interface AssetDeleteResult {
  role_id: string
  type: AssetType
  url: string
  restored_default: boolean
  default_available: boolean
}

export type AiTargetField = 'persona' | 'speaking_style' | 'schedule' | 'description'

export interface AiRequest {
  role_name: string
  brief_description?: string
  target_field: AiTargetField
  existing_text?: string
  instruction?: string
  role_id?: string
}

export interface DraftInput {
  name: string
  role_id: string
  description?: string
  author?: string
}

export interface RoleIdCheck {
  valid: boolean
  reason?: string
  suggestion?: string | null
}

export type RoleMetaPatch = Partial<Pick<RegistryRole, 'name' | 'description' | 'author'>>

/** 后端上限（契约「角色素材」）；前端先拦一次，后端仍会独立校验 */
export const ASSET_MAX_BYTES: Record<AssetType, number> = { avatar: 2 * 1024 * 1024, illustration: 5 * 1024 * 1024 }

/** 契约「AI 候选」：简介最多 4000 字符，补充要求最多 10000 */
export const AI_BRIEF_MAX = 4000
export const AI_INSTRUCTION_MAX = 10000

const role = (roleId: string) => `/v1/roles/${encodeURIComponent(roleId)}`
const docField = (kind: VersionedDocKind) => (kind === 'persona' ? 'text' : 'content')

class RoleStudioService {
  async getRole(roleId: string, signal?: AbortSignal): Promise<RoleDetail> {
    return unwrap(await apiClient.get<Envelope<RoleDetail>>(role(roleId), { signal }))
  }

  /**
   * K66 升级说话方式：用当前对话供应商改写成第 2 版（调两次模型，可能要一两分钟），什么都不保存。
   * 409 ROLE_VOICE_UPGRADE_NOT_ELIGIBLE / NOTEBOOK_SOURCE_CHANGED；422 AI_OUTPUT_INVALID
   */
  async previewVoiceUpgrade(roleId: string, sourceRevision: string, signal?: AbortSignal): Promise<VoiceUpgradePreview> {
    return unwrap(await apiClient.post<Envelope<VoiceUpgradePreview>>(`${role(roleId)}/voice-upgrade/preview`,
      { source_revision: sourceRevision }, { signal, timeout: 240_000 }))
  }

  /** 先整包备份再写入；409 ROLE_VOICE_UPGRADE_PREVIEW_EXPIRED（预览过期或用过）/ NOTEBOOK_SOURCE_CHANGED */
  async confirmVoiceUpgrade(roleId: string, preview: Pick<VoiceUpgradePreview, 'source_revision' | 'preview_token'>): Promise<VoiceUpgradeResult> {
    return unwrap(await apiClient.post<Envelope<VoiceUpgradeResult>>(`${role(roleId)}/voice-upgrade/confirm`,
      { source_revision: preview.source_revision, preview_token: preview.preview_token }))
  }

  /** 展示元数据即时生效（N2 契约：applied=true, requires_restart=false） */
  async patchRole(roleId: string, patch: RoleMetaPatch) {
    return unwrap(await apiClient.patch<Envelope<{ role: RegistryRole } & SaveOutcome>>(role(roleId), patch))
  }

  // ---------------------------------------------------------------- 人设 / 说话方式

  async getDoc(roleId: string, kind: VersionedDocKind, signal?: AbortSignal): Promise<VersionedDoc> {
    const data = unwrap(await apiClient.get<Envelope<Record<string, string | null>>>(`${role(roleId)}/${kind}`, { signal }))
    return { content: data[docField(kind)] ?? '', version: data.version ?? '', last_modified: data.last_modified ?? null }
  }

  async validateDoc(roleId: string, kind: VersionedDocKind, content: string, version: string): Promise<ValidationResult> {
    return unwrap(await apiClient.post<Envelope<ValidationResult>>(`${role(roleId)}/${kind}/validate`, {
      [docField(kind)]: content, version
    }))
  }

  async updateDoc(roleId: string, kind: VersionedDocKind, content: string, version: string): Promise<VersionedDoc & SaveOutcome> {
    const data = unwrap(await apiClient.post<Envelope<Record<string, unknown>>>(`${role(roleId)}/${kind}/update`, {
      [docField(kind)]: content, version
    }))
    return {
      content: String(data[docField(kind)] ?? content),
      version: String(data.version ?? ''),
      last_modified: (data.last_modified as string | null) ?? null,
      applied: data.applied === true,
      requires_restart: data.requires_restart === true,
      unchanged: data.unchanged === true
    }
  }

  // ---------------------------------------------------------------- 世界文件

  async getWorldFile(roleId: string, fileName: string, signal?: AbortSignal): Promise<WorldDoc> {
    const data = unwrap(await apiClient.get<Envelope<WorldDoc>>(`${role(roleId)}/world/${encodeURIComponent(fileName)}`, { signal }))
    return { content: data.content ?? '', last_modified: data.last_modified ?? null }
  }

  async validateWorldFile(roleId: string, fileName: string, content: string): Promise<ValidationResult> {
    return unwrap(await apiClient.post<Envelope<ValidationResult>>(
      `${role(roleId)}/world/${encodeURIComponent(fileName)}/validate`, { content }
    ))
  }

  async validateWorldStrict(roleId: string): Promise<StrictValidationResult> {
    return unwrap(await apiClient.post<Envelope<StrictValidationResult>>(`${role(roleId)}/world/validate-strict`))
  }

  async updateWorldFile(roleId: string, fileName: string, content: string): Promise<WorldDoc & SaveOutcome> {
    const data = unwrap(await apiClient.post<Envelope<Partial<WorldDoc> & Partial<SaveOutcome>>>(
      `${role(roleId)}/world/${encodeURIComponent(fileName)}/update`, { content }
    ))
    return {
      content: data.content ?? content,
      last_modified: data.last_modified ?? null,
      applied: data.applied === true,
      requires_restart: data.requires_restart === true
    }
  }

  // ---------------------------------------------------------------- 素材

  async uploadAsset(roleId: string, type: AssetType, blob: Blob): Promise<AssetUploadResult> {
    const form = new FormData()
    form.append('type', type)
    form.append('file', blob, `${type}.${blob.type === 'image/png' ? 'png' : blob.type === 'image/jpeg' ? 'jpg' : 'webp'}`)
    // 同 roles.importPackage：必须显式声明 multipart，否则 axios 会把 FormData 转成 JSON
    return unwrap(await apiClient.post<Envelope<AssetUploadResult>>(`${role(roleId)}/assets/upload`, form, {
      headers: { 'Content-Type': 'multipart/form-data' }
    }))
  }

  /** 移除上传的覆盖图，恢复包内默认素材；没有默认素材时 default_available=false */
  async deleteAsset(roleId: string, type: AssetType): Promise<AssetDeleteResult> {
    return unwrap(await apiClient.delete<Envelope<AssetDeleteResult>>(`${role(roleId)}/assets/${type}`))
  }

  // ---------------------------------------------------------------- 草稿（N3）

  async checkRoleId(roleId: string, signal?: AbortSignal): Promise<RoleIdCheck> {
    return unwrap(await apiClient.get<Envelope<RoleIdCheck>>('/v1/roles/validate-id', { params: { role_id: roleId }, signal }))
  }

  async createDraft(input: DraftInput): Promise<RegistryRole> {
    return unwrap(await apiClient.post<Envelope<RegistryRole>>('/v1/roles', input))
  }

  /** 草稿转正式角色（未启用）；缺项时 422 ROLE_PACKAGE_INVALID，details.issues 列出缺什么 */
  async finalize(roleId: string): Promise<RegistryRole> {
    return unwrap(await apiClient.post<Envelope<RegistryRole>>(`${role(roleId)}/finalize`))
  }

  // ---------------------------------------------------------------- AI 候选（R11）

  /** 流式生成；onDelta 收到的是未校验的片段，返回值才是通过后端校验的完整候选 */
  streamAi(request: AiRequest, onDelta: (text: string) => void, signal?: AbortSignal): Promise<AiCandidate> {
    return streamAiCompletion({
      url: apiClient.url('/v1/roles/studio/ai-complete'),
      headers: apiClient.authHeaders(),
      body: { ...request },
      onDelta,
      signal
    })
  }
}

export const roleStudioService = new RoleStudioService()
