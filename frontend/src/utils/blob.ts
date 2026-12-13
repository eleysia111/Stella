/**
 * 带鉴权的 Blob 读取与下载。<img src> 和 <a href> 不能带 X-API-Key 头，
 * 所以角色素材、诊断导出这类受保护资源要先用 fetch 取成 Blob，再交给 object URL。
 *
 * 本文件不依赖 Vue / axios，headers 与 fetch 由调用方注入，契约测试可直接在 vm 里加载。
 */

export interface BlobFetchOptions {
  headers?: Record<string, string>
  signal?: AbortSignal
  fetchImpl?: typeof fetch
}

export interface FetchedBlob {
  blob: Blob
  filename: string | null
  etag: string | null
  lastModified: string | null
  /** 其余响应头（跨域时只能读到后端 expose_headers 里列出的） */
  headers: Headers
}

/** 与 axios 错误同形，requestFailure() 可以直接归一化 */
export interface BlobHttpError extends Error {
  response?: { status: number; data: unknown }
}

export async function fetchBlob(url: string, options: BlobFetchOptions = {}): Promise<FetchedBlob> {
  const { headers = {}, signal, fetchImpl = fetch } = options
  const response = await fetchImpl(url, { headers, signal, cache: 'no-store' })
  if (!response.ok) {
    let data: unknown = null
    try {
      data = await response.json()
    } catch {
      // 非 JSON 错误体不透出正文，只保留状态码
      data = null
    }
    throw Object.assign(new Error(`Blob request ${url} failed with status ${response.status}`), {
      response: { status: response.status, data }
    }) as BlobHttpError
  }
  return {
    blob: await response.blob(),
    filename: filenameFromDisposition(response.headers.get('content-disposition')),
    etag: response.headers.get('etag'),
    lastModified: response.headers.get('last-modified'),
    headers: response.headers
  }
}

/**
 * 解析 Content-Disposition 的文件名：filename* (RFC 5987) 优先于 filename。
 * 结果去掉路径分隔符与控制字符，防止后端或代理给出的名字带目录穿越。
 */
export function filenameFromDisposition(header: string | null): string | null {
  if (!header) return null
  let name: string | null = null
  const extended = /filename\*\s*=\s*([^']*)'[^']*'([^;]+)/i.exec(header)
  if (extended) {
    try {
      name = decodeURIComponent(extended[2].trim())
    } catch {
      name = null
    }
  }
  if (!name) {
    const plain = /filename\s*=\s*("([^"]*)"|[^;]+)/i.exec(header)
    if (plain) name = (plain[2] ?? plain[1]).trim()
  }
  if (!name) return null
  // eslint-disable-next-line no-control-regex
  const safe = name.replace(/[\\/]/g, '_').replace(/[\u0000-\u001f\u007f]/g, '').trim()
  return safe && safe !== '.' && safe !== '..' ? safe : null
}

/** 触发浏览器下载；revoke 延后一拍，避免部分 WebView 在下载开始前就失效 */
export function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.rel = 'noopener'
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/**
 * object URL 的持有者：换图时先 revoke 旧的，组件卸载时调用 dispose()，避免内存泄漏。
 * 一个 <img> 用一个实例。
 */
export function createObjectUrlHolder() {
  let current: string | null = null
  return {
    set(blob: Blob | null) {
      if (current) URL.revokeObjectURL(current)
      current = blob ? URL.createObjectURL(blob) : null
      return current
    },
    get value() {
      return current
    },
    dispose() {
      if (current) URL.revokeObjectURL(current)
      current = null
    }
  }
}
