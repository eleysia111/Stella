/**
 * 契约门禁（F-V6，V1.0.1 审计 §1.1、§2）：前端调用的每个 API 路径都必须在后端导出的路由表里。
 *
 * 起因：伴侣主页调用了 5 个后端根本不存在的接口，F13 联调和 F14 验收都没发现（fixture 提供了它们）。
 * 路由表由后端导出到仓库根的 docs/API-ROUTES.json（V1-B1 交付），格式：
 *   { schema_version: 1, api_prefix: "/api", routes: [{ method, path }] }
 * 本地对照别的分支时可以用 STELLA_API_ROUTES 指定文件路径。
 *
 * 做法是静态扫描：src 下所有以 /v1/ 开头的字符串和模板字符串都算前端路径。
 * 模板里的 ${...} 当作一个路径段的通配；roleStudio 的 role(roleId) 展开为 /v1/roles/{id}。
 * 只比对路径，不比对 HTTP 方法：方法藏在 apiClient.get/post 的调用里，静态扫描拿不准，宁可不判也不误判。
 * 文件缺失时直接失败，不跳过：门禁就是要在路由表进 master 之后才放行。
 */
import assert from 'node:assert/strict'
import { readdir, readFile } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const frontendDir = fileURLToPath(new URL('..', import.meta.url))
const srcDir = path.join(frontendDir, 'src')
const routesFile = process.env.STELLA_API_ROUTES || path.join(frontendDir, '..', 'docs', 'API-ROUTES.json')

/** 只在开发面板和测试里出现、后端本来就没有的路径不算。目前为空，加入时写明理由 */
/**
 * 契约已验收、后端实现还在未合入分支上的路径：路径 → 出处。
 * 后端分支合入 master、docs/API-ROUTES.json 带上这些路由后，从这里删掉。
 */
const ALLOWED_EXTRA = new Map([
  // v1.1 合入时后端 K0–K4 已进入同一棵树，临时放行全部删除；以后新增路由必须先进后端路由表
  // v1.1.4 K19b–K19d 已合入，N12 的临时放行已全部删除（2026-11-29）
  // v1.1.8 K34 已合入、API-ROUTES.json 已带上不带 scope 的三条路径，D24 的临时放行已删除（2026-12-02）
  // v1.2 K46 已合入（543264d），四条批量路由已进 API-ROUTES.json，G35 的临时放行已删除（2026-12-10）
])

const WILDCARD = '{*}'

async function listSources(dir) {
  const entries = await readdir(dir, { withFileTypes: true })
  const files = await Promise.all(entries.map(entry => {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) return listSources(full)
    return /\.(ts|vue)$/.test(entry.name) ? [full] : []
  }))
  return files.flat()
}

/** 去掉注释，免得说明文字里的路径被当成调用 */
function stripComments(text) {
  return text.replace(/\/\*[\s\S]*?\*\//g, '').replace(/<!--[\s\S]*?-->/g, '').replace(/(^|[^:'"`])\/\/[^\n]*/g, '$1')
}

/** 把一段模板字符串规范成路径：${role(x)} 展开，其余 ${...} 变成通配段；去掉查询串 */
export function normalizeTemplate(raw) {
  let text = raw.replace(/\$\{\s*role\([^}]*\)\s*\}/g, `/v1/roles/${WILDCARD}`)
  text = text.replace(/\$\{[^}]*\}/g, WILDCARD)
  return text.split('?')[0].replace(/\/+$/, '')
}

/** 从源码里找出所有前端路径（字符串、模板字符串都算），记下出现的文件 */
export function extractPaths(source) {
  const found = new Set()
  const text = stripComments(source)
  for (const match of text.matchAll(/(['"])(\/v1\/[^'"\s]*)\1/g)) found.add(normalizeTemplate(match[2]))
  for (const match of text.matchAll(/`((?:\$\{\s*role\([^}]*\)\s*\}|\/v1\/)[^`]*)`/g)) found.add(normalizeTemplate(match[1]))
  return [...found].filter(item => item.startsWith('/v1/'))
}

const segments = value => value.split('/').filter(Boolean)
const isParam = segment => /^\{[^}]+\}$/.test(segment)

/**
 * 一个前端路径能不能落到某条后端路由上：段数相同，逐段要么字面相同，
 * 要么后端是参数段（{provider_id}），要么前端是通配段（模板变量）。
 */
export function matchesRoute(frontendPath, routePath) {
  const a = segments(frontendPath)
  const b = segments(routePath)
  if (a.length !== b.length) return false
  return a.every((segment, index) => segment === b[index] || isParam(b[index]) || segment === WILDCARD)
}

async function loadRoutes() {
  let raw
  try {
    raw = await readFile(routesFile, 'utf8')
  } catch (error) {
    assert.fail(`读不到后端路由表 ${routesFile}（${error.code}）。它由后端 V1-B1 导出进仓库；对照别的分支时用 STELLA_API_ROUTES 指定`)
  }
  const table = JSON.parse(raw)
  assert.equal(table.schema_version, 1, 'API-ROUTES.json 的 schema_version 不是 1，先确认格式变化')
  assert.equal(table.api_prefix, '/api', '前端的 baseURL 是 /api，前缀变了要一起改')
  assert.ok(Array.isArray(table.routes) && table.routes.length > 0, 'routes 必须是非空数组')
  for (const route of table.routes) {
    assert.ok(typeof route.method === 'string' && typeof route.path === 'string' && route.path.startsWith('/'), `路由格式不对：${JSON.stringify(route)}`)
  }
  return table.routes
}

test('路径规范化：模板变量变通配段，role(x) 展开，去掉查询串和结尾斜杠', () => {
  assert.equal(normalizeTemplate('/v1/settings/providers/${id}/test'), '/v1/settings/providers/{*}/test')
  assert.equal(normalizeTemplate('${role(roleId)}/world/${encodeURIComponent(fileName)}/validate'), '/v1/roles/{*}/world/{*}/validate')
  assert.equal(normalizeTemplate('/v1/memory/search?q=1'), '/v1/memory/search')
  assert.deepEqual(
    extractPaths("// '/v1/commented'\nconst a = '/v1/a'; const b = `/v1/b/${x}`; const c = `${role(id)}/finalize`"),
    ['/v1/a', '/v1/b/{*}', '/v1/roles/{*}/finalize']
  )
})

test('路由匹配：后端参数段匹配任意字面，前端通配段匹配任意段，段数必须相同', () => {
  assert.ok(matchesRoute('/v1/settings/providers/{*}/test', '/v1/settings/providers/{provider_id}/test'))
  assert.ok(matchesRoute('/v1/settings/providers/test', '/v1/settings/providers/test'))
  assert.ok(matchesRoute('/v1/roles/{*}/persona-prompt', '/v1/roles/{role_id}/persona-prompt'))
  assert.ok(!matchesRoute('/v1/roles/{*}', '/v1/roles/{role_id}/export'))
  assert.ok(!matchesRoute('/v1/roles/{*}/world-state', '/v1/roles/{role_id}/scope/{scope_id}/world-state'))
})

test('前端调用的每个路径都在后端路由表里（V1-B1 的 docs/API-ROUTES.json）', async () => {
  const routes = await loadRoutes()
  const files = await listSources(srcDir)
  const usage = new Map()
  for (const file of files) {
    for (const item of extractPaths(await readFile(file, 'utf8'))) {
      const list = usage.get(item) ?? []
      list.push(path.relative(frontendDir, file).replace(/\\/g, '/'))
      usage.set(item, list)
    }
  }
  assert.ok(usage.size > 20, `只扫到 ${usage.size} 个路径，扫描规则可能失效了`)

  const missing = [...usage.entries()]
    .filter(([item]) => !ALLOWED_EXTRA.has(item) && !routes.some(route => matchesRoute(item, route.path)))
    .map(([item, where]) => `  ${item}    ← ${[...new Set(where)].join(', ')}`)
  assert.equal(missing.length, 0, `前端调用了后端路由表里没有的路径（${routesFile}）：\n${missing.join('\n')}`)
})
