/**
 * API 端点定义
 * 所有 API 路由的集中管理
 */

export const API_ENDPOINTS = {
  // 状态检查
  health: '/v1/status/health',

  // 系统信息
  systemInfo: '/v1/status/system-info',
  systemStats: '/v1/status/stats',

  // 系统状态与后台任务（返工文档 N5 / N2）
  systemState: '/v1/system/state',
  systemRestart: '/v1/system/restart',
  systemJob: (jobId: string) => `/v1/system/jobs/${jobId}`,

  // 设置
  settings: '/v1/settings',
  settingsGet: (key: string) => `/v1/settings/${key}`,
  settingsUpdate: '/v1/settings',
  // 供应商（返工文档 R2 / R3 / N1）
  providers: '/v1/settings/providers',
  provider: (id: string) => `/v1/settings/providers/${id}`,
  providerModels: (id: string) => `/v1/settings/providers/${id}/models`,
  providerTest: (id: string) => `/v1/settings/providers/${id}/test`,
  /** V1-B2：测试还没保存的配置（审计 §3.1，路径 11-13 用户确认） */
  providerDraftTest: '/v1/settings/providers/test',
  activeProvider: '/v1/settings/active-provider',
  /** N12 §2（K19a）：生图的使用中单独一个接口；DELETE 取消 */
  activeImageProvider: '/v1/settings/active-image-provider',
  settingsApi: '/v1/settings/api',

  // 记忆
  memoryList: '/v1/memory',
  memoryCreate: '/v1/memory',
  memoryDetail: (id: string) => `/v1/memory/${id}`,
  memoryUpdate: (id: string) => `/v1/memory/${id}`,
  memoryDelete: (id: string) => `/v1/memory/${id}`,
  memorySearch: '/v1/memory/search',
  memoryEpisodes: '/v1/memory/episodes',
  /** K44：微故事回填进度 */
  memoryNarrativeStatus: '/v1/memory/episodes/narrative-status',
  memoryEvidence: (id: string) => `/v1/memory/episodes/${id}/evidence`,
  memoryTrace: (id: string) => `/v1/memory/${id}/trace`,

  // 联系人
  contactsList: '/v1/contacts',
  contactsCreate: '/v1/contacts',
  contactsDetail: (id: string) => `/v1/contacts/${id}`,
  contactsUpdate: (id: string) => `/v1/contacts/${id}`,
  contactsDelete: (id: string) => `/v1/contacts/${id}`,
  contactsRelationshipList: '/v1/contacts/list',
  contactsRelationship: (entityId: string) => `/v1/contacts/${entityId}/relationship`,
  contactsRelationshipEvidence: (entityId: string) => `/v1/contacts/${entityId}/relationship-evidence`,
  contactsEmotion: (entityId: string) => `/v1/contacts/${entityId}/emotion`,
  contactsFacts: (entityId: string) => `/v1/contacts/${entityId}/facts`,
  contactsImpression: (entityId: string) => `/v1/contacts/${entityId}/impression`,
  contactsImpressionRefresh: (entityId: string) => `/v1/contacts/${entityId}/impression/refresh`,

  // 角色
  rolesList: '/v1/roles',
  rolesCreate: '/v1/roles',
  rolesDetail: (id: string) => `/v1/roles/${id}`,
  rolesUpdate: (id: string) => `/v1/roles/${id}`,
  rolesDelete: (id: string) => `/v1/roles/${id}`,
  rolesImport: '/v1/roles/import',
  rolesBundledList: '/v1/roles/list',
  rolesContexts: '/v1/roles/contexts',
  rolesActivate: (id: string) => `/v1/roles/${id}/activate`,
  rolesExport: (id: string) => `/v1/roles/${id}/export`,
  rolesPersonaPrompt: (roleId: string) => `/v1/roles/${roleId}/persona-prompt`,
  rolesPersonaValidate: (roleId: string) => `/v1/roles/${roleId}/persona-prompt/validate`,
  rolesPersonaUpdate: (roleId: string) => `/v1/roles/${roleId}/persona-prompt/update`,
  rolesWorldFile: (roleId: string, fileName: string) => `/v1/roles/${roleId}/world/${fileName}`,
  rolesWorldValidate: (roleId: string, fileName: string) => `/v1/roles/${roleId}/world/${fileName}/validate`,
  rolesWorldValidateStrict: (roleId: string) => `/v1/roles/${roleId}/world/validate-strict`,
  rolesWorldUpdate: (roleId: string, fileName: string) => `/v1/roles/${roleId}/world/${fileName}/update`,

  // 诊断
  diagnosticsRun: '/v1/diagnostics/run',
  diagnosticsLogs: '/v1/diagnostics/logs',
  diagnosticsLogsStream: '/v1/diagnostics/logs/stream',
  diagnosticsExport: '/v1/diagnostics/export',

  // 备份管理
  backupCreate: '/v1/config/backup/create',
  backupList: '/v1/config/backup/list',
  backupRestore: (backupId: string) => `/v1/config/backup/${backupId}/restore`,
  backupDelete: (backupId: string) => `/v1/config/backup/${backupId}`
}

export const API_BASE_URL = '/api'
