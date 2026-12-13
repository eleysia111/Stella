import { apiClient } from './client'
import { openEventStream, type EventStreamOptions } from '@/utils/sse'
import { fetchBlob, type BlobFetchOptions } from '@/utils/blob'

/**
 * 不走 axios 的请求统一从这里发：与 axios 同一个 base（开发时同源 /api，桌面端为宿主给的 origin + /api）
 * 与同一套鉴权头。页面不直接调用 utils/sse、utils/blob，避免各自拼 URL 和头。
 */

export function openApiEventStream(path: string, options: Omit<EventStreamOptions, 'url' | 'headers'>) {
  return openEventStream({ ...options, url: apiClient.url(path), headers: apiClient.authHeaders() })
}

export function fetchApiBlob(path: string, options: Omit<BlobFetchOptions, 'headers'> = {}) {
  return fetchBlob(apiClient.url(path), { ...options, headers: apiClient.authHeaders() })
}
