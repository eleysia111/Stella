import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const srcRoot = new URL('../src/', import.meta.url)

const FILES = [
  'api/client.ts',
  'api/endpoints.ts',
  'api/response.ts',
  'api/errors.ts',
  'api/memory.ts',
  'api/constellation.ts',
  'api/world.ts',
  'api/beliefs.ts',
  'api/companion.ts',
  'api/contacts.ts',
  'api/roles.ts',
  'api/roles.ts',
  'api/settings.ts',
  'stores/roleContext.ts',
  'stores/scopedCatalog.ts',
  'stores/memory.ts',
  'stores/contacts.ts',
  'stores/memoryView.ts',
  'stores/settings.ts',
  'utils/memoryPresentation.ts',
  'utils/time.ts',
  'utils/sendDiagnostics.ts',
  'utils/logDetailText.ts',
  'api/status.ts',
  'api/system.ts',
  'api/diagnostics.ts',
  'api/logEventLabels.ts',
  'utils/backendErrors.ts',
  'api/backup.ts',
  'api/transport.ts',
  'utils/sse.ts',
  'utils/blob.ts',
  'utils/console.ts',
  'utils/jobs.ts',
  'stores/system.ts',
  'api/transport.ts',
  'utils/sse.ts',
  'utils/blob.ts',
  'stores/roles.ts',
  'api/roleStudio.ts',
  'utils/aiStream.ts',
  'components/studio/generation/labels.ts',
  'api/stickers.ts'
]

const sources = new Map()
for (const file of FILES) {
  sources.set(file, await readFile(new URL(file, srcRoot), 'utf8'))
}

function transpile(path) {
  return ts.transpileModule(sources.get(path), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }
  }).outputText
}

function resolvePath(specifier) {
  const spec = specifier.startsWith('@/') ? specifier.slice(2) : specifier.replace(/^\.\//, '')
  const matches = [...sources.keys()].filter(file => file === `${spec}.ts` || file.endsWith(`/${spec}.ts`))
  if (matches.length !== 1) throw new Error(`Cannot resolve "${specifier}": ${matches.join(', ') || 'no match'}`)
  return matches[0]
}

/** vm 上下文里创建的数组与宿主数组原型不同，深比较前先归一化。 */
const plain = value => JSON.parse(JSON.stringify(value ?? null))

const successEnvelope = data => ({ success: true, data, error: null, meta: {} })
const pageEnvelope = (items, total, page = 1, pageSize = 20) => successEnvelope({ items, total, page, pageSize })

test('角色上下文按 Core 的 data.items 结构解包', async () => {
  const items = [
    // D24 §7.5：每个角色只绑定 wechatauto；前端只用 role_id
    { role_id: 'role-a', scopes: ['wechatauto'] },
    { role_id: 'role-b', scopes: ['wechatauto'] }
  ]
  const env = createEnv(() => successEnvelope({ items }))
  const { rolesService } = env.load('api/roles.ts')

  assert.deepEqual(plain(await rolesService.getContexts()), items)
  assert.equal(env.requests[0].url, '/v1/roles/contexts')
})

test('运行中的伴侣：有字段取字段，null 表示没有运行，缺字段视为未知而不是猜', async () => {
  const items = [{ role_id: 'role-a', scopes: ['wechatauto'] }]
  for (const [data, expected] of [
    [{ items, active_role_id: 'role-a' }, 'role-a'],
    [{ items, active_role_id: null }, null],
    [{ items }, undefined]
  ]) {
    const env = createEnv(() => successEnvelope(data))
    const { rolesService } = env.load('api/roles.ts')
    const snapshot = await rolesService.getContextsSnapshot()
    assert.equal(snapshot.activeRoleId, expected)
    assert.deepEqual(plain(snapshot.items), items)
  }
})

function failure(status, code, requestId = 'req-1') {
  return Object.assign(new Error(`${status} ${code}`), {
    response: { status, data: { success: false, error: { code, message: code }, meta: { request_id: requestId } } }
  })
}

/**
 * 用最小 Vue/Pinia 替身加载真实 store，验证 store 与 service 的行为。
 * 查看中的角色用可写 ref 模拟，watcher 记录后由 flushScope() 手动触发（D24 起上下文只有 role_id）。
 */
function createEnv(handler) {
  const requests = []
  const watchers = []
  const contextRef = { value: null }
  const roleContextStore = {
    get context() { return contextRef.value },
    get hasContext() { return Boolean(contextRef.value) },
    get contextLabel() { return contextRef.value?.role_id ?? '未设置' },
    setContext(value) { contextRef.value = value || null },
    clearContext() { contextRef.value = null }
  }

  function call(method, url, body, config) {
    const request = { method, url, params: (config && config.params) || {}, headers: (config && config.headers) || {}, body, signal: config && config.signal, timeout: config && config.timeout }
    requests.push(request)
    return handler(request)
  }

  const axiosFake = {
    create: config => ({
      defaults: { ...config },
      interceptors: { request: { use() {} }, response: { use() {} } },
      get: async (url, config) => call('GET', url, config?.data, config),
      post: async (url, body, config) => call('POST', url, body, config),
      put: async (url, body, config) => call('PUT', url, body, config),
      patch: async (url, body, config) => call('PATCH', url, body, config),
      delete: async (url, config) => call('DELETE', url, config?.data, config)
    })
  }

  const vue = {
    ref: value => ({ value }),
    reactive: value => value,
    computed: getter => ({ get value() { return getter() } }),
    watch(source, callback) {
      watchers.push({ source, callback })
      return () => {}
    }
  }

  const cache = new Map()
  function load(path) {
    if (cache.has(path)) return cache.get(path).exports
    const module = { exports: {} }
    cache.set(path, module)
    const require = specifier => {
      if (specifier === 'axios') return { __esModule: true, default: axiosFake }
      if (specifier === 'vue') return vue
      if (specifier === 'pinia') return { defineStore: (_name, setup) => setup }
      if (specifier === './roleContext' || specifier === '@/stores/roleContext') return { useRoleContextStore: () => roleContextStore }
      return load(resolvePath(specifier))
    }
    vm.runInNewContext(transpile(path), {
      module,
      exports: module.exports,
      require,
      console: { error() {}, warn() {}, log() {} },
      Promise, Error, Object, Array, String, Number, Boolean, JSON, Math, Date,
      Map, Set, RegExp, encodeURIComponent, decodeURIComponent, FormData, File, Blob, URL,
      setTimeout, clearTimeout, AbortController
    }, { filename: path })
    return module.exports
  }

  function flushScope() {
    for (const watcher of watchers) watcher.callback(watcher.source(), undefined)
  }

  return { load, requests, roleContextStore, contextRef, flushScope }
}

const episodeFixture = (index, month = 1) => ({
  id: `ep-${index}`,
  summary: `摘要 ${index}`,
  narrative: null,
  narrative_kind: 'deterministic_multi_event',
  occurred_at: `2026-${String(month).padStart(2, '0')}-03T09:30:00Z`,
  entity_ids: ['contact-17'],
  importance: 0.72,
  retention_score: null,
  dormant: false,
  evidence_count: 2,
  promoted_semantic_count: 1,
  retention: 'mid'
})

test('时间轴按服务端游标分页，before 原样透传并按 id 去重', async () => {
  const pages = Array.from({ length: 5 }, (_, page) => successEnvelope({
    items: Array.from({ length: 20 }, (_, offset) => episodeFixture(page * 20 + offset)),
    next_cursor: page === 4 ? null : `cursor-${page + 1}`,
    total_estimate: 100
  }))
  const env = createEnv(request => {
    const index = request.params.before ? Number(String(request.params.before).split('-')[1]) : 0
    return pages[index]
  })
  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })

  for (let round = 0; round < 5; round += 1) await store.loadMore()

  assert.equal(env.requests.length, 5)
  assert.deepEqual(
    env.requests.map(request => request.params.before),
    [undefined, 'cursor-1', 'cursor-2', 'cursor-3', 'cursor-4']
  )
  assert.ok(env.requests.every(request => request.params.limit === 20))
  assert.equal(store.episodes.value.length, 100)
  assert.equal(new Set(store.episodes.value.map(item => item.id)).size, 100)
  assert.equal(store.hasMore.value, false)

  await store.loadMore()
  assert.equal(env.requests.length, 5, '到底后不得再发请求')

  const { monthGroups } = env.load('utils/memoryPresentation.ts')
  const groups = monthGroups(store.episodes.value)
  assert.deepEqual(plain(groups.map(group => group.label)), ['2026 年 1 月'])
  assert.equal(groups[0].chunks.length, 10, '同月超过 10 张拆成阅读组')
})

test('应用筛选重置游标，休眠与时间/重要度全部走服务端参数', async () => {
  const env = createEnv(() => successEnvelope({ items: [], next_cursor: null, total_estimate: 0 }))
  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })
  await store.loadMore()
  assert.equal(env.requests.length, 1)

  await store.applyFilters({
    include_dormant: true,
    occurred_after: '2026-01-01T00:00:00.000Z',
    occurred_before: '2026-01-31T23:59:59.999Z',
    importance_min: 0.2,
    importance_max: 0.8
  })

  const last = env.requests.at(-1)
  assert.equal(last.params.include_dormant, true)
  assert.equal(last.params.occurred_after, '2026-01-01T00:00:00.000Z')
  assert.equal(last.params.occurred_before, '2026-01-31T23:59:59.999Z')
  assert.equal(last.params.importance_min, 0.2)
  assert.equal(last.params.importance_max, 0.8)
  assert.equal(last.params.before, undefined, '筛选后必须重置游标')
  assert.equal(last.params.role_id, 'role-a')
  assert.equal('scope_id' in last.params, false, 'D24：不再传 scope_id')
})

test('换了查看的角色立即清空，旧响应不得回填', async () => {
  let release
  const env = createEnv(() => new Promise(resolve => { release = resolve }))
  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })

  const pending = store.loadMore()
  assert.equal(env.requests.length, 1)

  env.roleContextStore.setContext({ role_id: 'role-b' })
  env.flushScope()
  assert.deepEqual(plain(store.episodes.value), [])
  assert.equal(store.started.value, false)

  release(successEnvelope({ items: [episodeFixture(0)], next_cursor: null, total_estimate: 1 }))
  await pending
  assert.deepEqual(plain(store.episodes.value), [], '旧角色的响应必须被丢弃')
})

test('没选角色时零请求', async () => {
  const env = createEnv(() => successEnvelope({ items: [], next_cursor: null, total_estimate: 0 }))
  const view = env.load('stores/memoryView.ts').useMemoryViewStore()
  const memory = env.load('stores/memory.ts').useMemoryStore()
  const contacts = env.load('stores/contacts.ts').useContactsStore()

  await view.loadMore()
  await memory.fetchMemories()
  await contacts.fetchContacts()

  assert.equal(env.requests.length, 0)
  assert.deepEqual(plain(view.episodes.value), [])
  assert.deepEqual(plain(memory.memories.value), [])
  assert.deepEqual(plain(contacts.contacts.value), [])
})

test('证据按 500 条续读，媒体标记只改展示', async () => {
  const first = Array.from({ length: 500 }, (_, index) => ({
    id: `ev-${index}`,
    memory_id: 'm-1',
    occurred_at: '2026-01-01T00:00:00Z',
    content: index === 0 ? '[sticker media_unavailable=1] 你好' : `事件 ${index}`,
    entity_ids: []
  }))
  const second = Array.from({ length: 20 }, (_, index) => ({
    id: `ev-${500 + index}`,
    memory_id: 'm-1',
    occurred_at: '2026-01-01T00:00:00Z',
    content: '尾页事件',
    entity_ids: []
  }))
  const env = createEnv(request => {
    if (request.url.endsWith('/evidence')) {
      const offset = request.params.offset || 0
      return successEnvelope({
        items: offset === 0 ? first : second,
        total: 520,
        offset,
        count: offset === 0 ? 500 : 20
      })
    }
    return successEnvelope({})
  })
  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })
  store.selectEpisode({ id: 'ep-1' })

  await store.loadEvidence()
  assert.equal(store.evidence.value.length, 500)
  assert.equal(env.requests[0].params.limit, 500)

  await store.loadEvidence()
  assert.equal(store.evidence.value.length, 520)
  assert.equal(store.evidenceOffset.value, 520)
  assert.equal(env.requests.at(-1).params.offset, 500)

  await store.loadEvidence()
  assert.equal(env.requests.filter(request => request.url.endsWith('/evidence')).length, 2, '读完后不得再请求')

  const { readableContent } = env.load('utils/memoryPresentation.ts')
  assert.equal(store.evidence.value[0].content, '[sticker media_unavailable=1] 你好', '原文必须保留')
  assert.equal(readableContent(store.evidence.value[0].content), '[表情互动] 你好')
})

test('认知只展示经 trace 核实的晋升产物，未完成时不得断言为空', async () => {
  const directory = [
    { id: 'sem-hit', layer: 'semantic', content: '已验证', confidence: 0.9, metadata: { promotion: { source_episode_id: 'ep-other' } } },
    { id: 'sem-miss', layer: 'semantic', content: '不相关', confidence: 0.5 },
    { id: 'sem-409', layer: 'semantic', content: '不可溯源' },
    { id: 'mem-event', layer: 'event', content: '原始事件' }
  ]
  let retryReady = false
  const env = createEnv(request => {
    if (request.url === '/v1/memory') return pageEnvelope(directory, directory.length)
    const id = request.url.split('/')[3]
    if (id === 'sem-409') {
      if (!retryReady) throw failure(409, 'INCOMPLETE_TRACE')
      return successEnvelope({
        memory: directory[2],
        path_types: ['promotion'],
        episodes: [{ id: 'ep-1', summary: 's', created_at: '2026-01-01T00:00:00Z', dormant: false }],
        events: []
      })
    }
    if (id === 'sem-hit') {
      return successEnvelope({
        memory: directory[0],
        path_types: ['promotion'],
        episodes: [{ id: 'ep-1', summary: 's', created_at: '2026-01-01T00:00:00Z', dormant: false }],
        events: []
      })
    }
    return successEnvelope({
      memory: directory[1],
      path_types: ['extraction'],
      episodes: [{ id: 'ep-2', summary: 's', created_at: '2026-01-01T00:00:00Z', dormant: false }],
      events: []
    })
  })

  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })
  store.selectEpisode({ id: 'ep-1' })

  await store.scanCognition()
  assert.deepEqual(plain(store.cognition.value.map(item => item.id)), ['sem-hit'], 'metadata 指向别的 episode 也必须靠 trace 核实')
  assert.equal(store.checked.value, 2)
  assert.equal(Object.keys(store.unresolved.value).length, 1)
  assert.equal(store.cognitionComplete.value, false, '有失败项时不得标记完成')
  assert.equal(store.directoryDone.value, true)
  assert.ok(env.requests.some(request => request.url === '/v1/memory/sem-409/trace'))

  retryReady = true
  await store.scanCognition(true)
  assert.deepEqual(plain(store.cognition.value.map(item => item.id).sort()), ['sem-409', 'sem-hit'])
  assert.equal(Object.keys(store.unresolved.value).length, 0)
  assert.equal(store.cognitionComplete.value, true)
})

test('目录未读完时不得标记核查完成', async () => {
  const directory = Array.from({ length: 45 }, (_, index) => ({
    id: `sem-${index}`,
    layer: 'semantic',
    content: `语义 ${index}`,
    confidence: 0.6
  }))
  const env = createEnv(request => {
    if (request.url === '/v1/memory') {
      const page = request.params.page || 1
      const slice = directory.slice((page - 1) * 20, page * 20)
      return pageEnvelope(slice, directory.length, page, 20)
    }
    const id = request.url.split('/')[3]
    return successEnvelope({
      memory: { id, layer: 'semantic', content: id },
      path_types: ['promotion'],
      episodes: [{ id: 'ep-1', summary: 's', created_at: '2026-01-01T00:00:00Z', dormant: false }],
      events: []
    })
  })
  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })
  store.selectEpisode({ id: 'ep-1' })

  await store.scanCognition()
  assert.equal(store.directoryDone.value, false, '45 条目录一次只读 20 条')
  assert.equal(store.cognitionComplete.value, false)
})

test('错误按状态码映射，取消不算失败', async () => {
  const env = createEnv(() => { throw failure(503, 'SERVICE_UNAVAILABLE', 'req-503') })
  const response = env.load('api/response.ts')
  assert.match(response.failureText(failure(401, 'UNAUTHORIZED')), /鉴权失败.*401.*UNAUTHORIZED.*request_id=req-1/)
  assert.match(response.failureText(failure(404, 'NOT_FOUND')), /记录不存在.*404/)
  assert.match(response.failureText(failure(409, 'INCOMPLETE_TRACE')), /溯源不完整.*409.*INCOMPLETE_TRACE/)
  assert.match(response.failureText(failure(422, 'INVALID_INPUT')), /请求参数无效.*422/)
  assert.match(response.failureText(failure(503, 'SERVICE_UNAVAILABLE', 'req-503')), /Core 尚未连接.*503.*request_id=req-503/)
  assert.match(response.failureText(Object.assign(new Error('net'), { code: 'ERR_NETWORK' })), /无法连接 API.*network.*ERR_NETWORK/)
  // G34：后台任务失败带回登记过的业务码、没有 HTTP 状态码时不是网络问题，不写 network
  const jobFailure = response.requestFailure(Object.assign(new Error('job failed'), { code: 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE' }))
  assert.equal(response.failureStatusLabel(jobFailure), null)
  assert.doesNotMatch(response.failureText(jobFailure), /network/)
  assert.match(response.failureText(jobFailure), /读不到当前微信账号的身份.*\[WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE\]/)
  assert.equal(response.failureStatusLabel({ status: null, code: 'ERR_NETWORK' }), 'network')
  assert.equal(response.failureStatusLabel({ status: 409, code: 'INCOMPLETE_TRACE' }), '409')
  assert.equal(response.isCanceled(Object.assign(new Error('c'), { code: 'ERR_CANCELED' })), true)
  assert.equal(response.isCanceled(failure(500, 'X')), false)

  const store = env.load('stores/memoryView.ts').useMemoryViewStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })
  await store.loadMore()
  assert.match(store.error.value, /Core 尚未连接/)
  assert.deepEqual(plain(store.episodes.value), [])
})

test('管理目录使用服务端分页与 total=0，提交载荷不含 email/phone', async () => {
  const env = createEnv(request => {
    if (request.url === '/v1/memory') return pageEnvelope([], 0, request.params.page || 1, request.params.pageSize || 20)
    if (request.url === '/v1/contacts') return pageEnvelope([], 0, request.params.page || 1, request.params.pageSize || 20)
    return successEnvelope({ id: 'created' })
  })
  const memoryStore = env.load('stores/memory.ts').useMemoryStore()
  const contactsStore = env.load('stores/contacts.ts').useContactsStore()
  env.roleContextStore.setContext({ role_id: 'role-a' })

  await memoryStore.fetchMemories({ page: 2, pageSize: 20 })
  const listRequest = env.requests.find(request => request.url === '/v1/memory')
  assert.equal(listRequest.params.page, 2)
  assert.equal(listRequest.params.pageSize, 20)
  assert.equal(listRequest.params.role_id, 'role-a')
  assert.equal('scope_id' in listRequest.params, false, 'D24：不再传 scope_id')
  assert.ok(Array.isArray(listRequest.params.layers) && !listRequest.params.layers.includes('event'), 'G31：默认不列事件层')
  memoryStore.showEventLayer.value = true
  await memoryStore.fetchMemories()
  const allLayers = env.requests.filter(request => request.url === '/v1/memory').at(-1)
  // K43 / K45：K37 标记的 turn 事件只在 layers 含 event 时返回，所以勾选后显式带上 event，而不是不传
  assert.ok(Array.isArray(allLayers.params.layers) && allLayers.params.layers.includes('event'), 'G34：勾选事件层后带上 event')
  memoryStore.showEventLayer.value = false
  assert.equal(memoryStore.totalCount.value, 0, 'total=0 必须保留，不能回退成数组长度')
  assert.deepEqual(plain(memoryStore.memories.value), [])

  await contactsStore.fetchContacts()
  const contactRequest = env.requests.find(request => request.url === '/v1/contacts')
  assert.equal(contactRequest.params.page, 1)
  assert.equal(contactRequest.params.pageSize, 20)

  await contactsStore.addContact({ name: 'A', email: 'a@b.c', phone: '123', tags: [], description: '' })
  const created = env.requests.find(request => request.method === 'POST')
  assert.deepEqual(Object.keys(created.body).sort(), ['description', 'entity_id', 'name', 'relatedRoles', 'tags'])
  assert.equal('email' in created.body, false)
  assert.equal('phone' in created.body, false)

  await memoryStore.updateMemory('m1', { title: 'T', content: 'C', untrusted: 'must-not-send' })
  const updated = env.requests.find(request => request.method === 'PUT')
  assert.deepEqual(Object.keys(updated.body).sort(), ['content', 'relatedMemories', 'tags', 'title'])
})

test('联系人关系证据按包络解包并显式请求 500 条', async () => {
  const env = createEnv(() => successEnvelope({
    evidence: [{
      timestamp: '2026-01-01T00:00:00Z',
      event_type: 'relationship_signal',
      evidence_summary: 'Persisted relationship evidence',
      source_memory_ids: ['m1'],
      source_event_ids: ['e1'],
      impact: { dimension: 'trust', change: 0.1 },
      valence: 0,
      importance: 0.5
    }],
    total: 70,
    offset: 0,
    count: 1
  }))
  const contacts = env.load('api/contacts.ts').contactsService
  const result = await contacts.getRelationshipEvidence('entity-1', 'role-a', 0)
  assert.equal(result.total, 70)
  assert.equal(result.evidence.length, 1)
  assert.equal(env.requests[0].params.limit, 500)
  assert.equal(env.requests[0].params.offset, 0)
  assert.equal(env.requests[0].params.role_id, 'role-a')
  assert.equal('scope_id' in env.requests[0].params, false, 'D24：不再传 scope_id')
})

test('关系证据为空时后端的 404 转成空页，其余错误照常抛出', async () => {
  // 后端对「该联系人尚无证据」回 404 而不是空集合，但这是正常空态，
  // 不该在联系人详情里显示成红字错误。
  const missing = createEnv(() => { throw failure(404, 'NOT_FOUND') })
  const result = await missing.load('api/contacts.ts').contactsService
    .getRelationshipEvidence('entity-1', 'role-a', 0)
  assert.deepEqual(plain(result), { evidence: [], total: 0, offset: 0, count: 0 })

  // 真正的故障不能被这条兜底吞掉
  const denied = createEnv(() => { throw failure(403, 'CROSS_ROLE_ACCESS_DENIED') })
  await assert.rejects(
    () => denied.load('api/contacts.ts').contactsService
      .getRelationshipEvidence('entity-1', 'role-a', 0),
    /403/
  )

  // 404 但错误码不是 NOT_FOUND（例如路由本身不存在）也要抛，避免掩盖契约漂移
  const routeGone = createEnv(() => { throw failure(404, 'ROLE_NOT_FOUND') })
  await assert.rejects(
    () => routeGone.load('api/contacts.ts').contactsService
      .getRelationshipEvidence('entity-1', 'role-a', 0),
    /404/
  )
})

test('证据去重按来源数组判定，缺单数 ID 时不误并不同来源', () => {
  const env = createEnv(() => successEnvelope({}))
  const { evidenceDedupeKey } = env.load('api/contacts.ts')
  const base = {
    timestamp: '2026-01-01T00:00:00Z',
    event_type: 'relationship_signal',
    evidence_summary: 'Persisted relationship evidence',
    impact: { dimension: 'trust', change: 0.1 },
    valence: 0,
    importance: 0.5
  }

  // fixture 额外提供单数 source_memory_id，掩盖了这个场景：同时间、同摘要、
  // 来源数组不同且无单数 ID。旧键只读单数字段，会把两条误并成一条。
  const left = { ...base, source_memory_ids: ['m1'], source_event_ids: ['e1'] }
  const right = { ...base, source_memory_ids: ['m2'], source_event_ids: ['e2'] }
  assert.notEqual(evidenceDedupeKey(left), evidenceDedupeKey(right), '不同来源不得共用一个键')

  const seen = new Set([left, right].map(evidenceDedupeKey))
  assert.equal(seen.size, 2, '两条不同来源的证据都必须保留')

  // 来源相同但后端返回顺序不同，必须判为同一条，否则会重复渲染。
  const ordered = { ...base, source_memory_ids: ['m1', 'm2'], source_event_ids: ['e1'] }
  const permuted = { ...base, source_memory_ids: ['m2', 'm1'], source_event_ids: ['e1'] }
  assert.equal(evidenceDedupeKey(ordered), evidenceDedupeKey(permuted), '数组顺序不同不得判为两条')

  // 来源标识全空时退回时间 + 摘要，这是已知残留限制，不是修复目标。
  const bare = { ...base, source_memory_ids: [], source_event_ids: [] }
  assert.equal(evidenceDedupeKey(bare), evidenceDedupeKey({ ...bare }))
})

test('月份分组只由实际记录生成，来源按 extracted_by 识别', () => {
  const env = createEnv(() => successEnvelope({}))
  const { monthGroups, readableContent, sourceTypeLabel } = env.load('utils/memoryPresentation.ts')

  const groups = monthGroups([
    { id: 'a', occurred_at: '2026-03-01T00:00:00Z' },
    { id: 'b', occurred_at: '2026-01-01T00:00:00Z' },
    { id: 'c', occurred_at: '2026-01-02T00:00:00Z' }
  ])
  assert.deepEqual(plain(groups.map(group => group.label)), ['2026 年 3 月', '2026 年 1 月'], '不得生成空月份')
  assert.equal(groups[1].chunks[0].length, 2)

  assert.equal(readableContent('x [sticker media_unavailable=a b] y'), 'x [表情互动] y')
  assert.equal(readableContent('普通文本'), '普通文本')

  // G31：来源只给中文，不再把 extracted_by 原值拼进徽章
  assert.equal(sourceTypeLabel({ provenance: { extracted_by: 'desktop_user' } }), '手动录入')
  assert.equal(sourceTypeLabel({ provenance: { extracted_by: 'stella.episode_promotion' } }), '记忆晋升')
  assert.equal(sourceTypeLabel({}), '来源未记录')
})

test('settings migration removes nested cached secrets before remote loading', async () => {
  const localStorageData = new Map()
  const localStorage = {
    getItem: key => localStorageData.get(key) ?? null,
    setItem: (key, value) => localStorageData.set(key, value),
    removeItem: key => localStorageData.delete(key)
  }
  const requests = []
  const axios = {
    create: () => ({
      interceptors: { request: { use() {} }, response: { use() {} } },
      get: async (url, config) => {
        requests.push({ url, config })
        return successEnvelope({ api: {}, providers: [], advanced: {} })
      },
      post: async (url, body, config) => { requests.push({ url, body, config }); return successEnvelope({}) },
      put: async (url, body, config) => { requests.push({ url, body, config }); return successEnvelope({}) },
      delete: async (url, config) => { requests.push({ url, config }); return successEnvelope({}) }
    })
  }
  const cache = new Map()
  const load = path => {
    if (cache.has(path)) return cache.get(path).exports
    const module = { exports: {} }
    cache.set(path, module)
    const require = specifier => {
      if (specifier === 'axios') return { __esModule: true, default: axios }
      if (specifier === 'vue') {
        return {
          ref: value => ({ value }),
          computed: getter => ({ get value() { return getter() } }),
          watch() { return () => {} }
        }
      }
      if (specifier === 'pinia') return { defineStore: (_name, setup) => setup }
      return load(resolvePath(specifier))
    }
    vm.runInNewContext(transpile(path), {
      module, exports: module.exports, require,
      console: { error() {} }, localStorage, process: { env: {} },
      Promise, Error, Object, Array, String, Number, Boolean, JSON, Math, Date,
      Map, Set, RegExp, encodeURIComponent, setTimeout, clearTimeout
    }, { filename: path })
    return module.exports
  }

  localStorageData.set('stella_api_config', JSON.stringify({ apiKey: 'old-api-secret', timeout: 30000 }))
  localStorageData.set('stella_providers', JSON.stringify([{ apiKey: 'old-provider-secret', nested: { apiKey: 'also-secret' }, name: 'saved' }]))
  localStorageData.set('stella_advanced_settings', 'not-json')

  const service = load('api/settings.ts').settingsService
  await service.getSettings()
  assert.equal(JSON.parse(localStorageData.get('stella_api_config')).apiKey, '')
  const providers = JSON.parse(localStorageData.get('stella_providers'))
  assert.equal(providers[0].apiKey, '')
  assert.equal(providers[0].nested.apiKey, '')
  assert.equal(providers[0].name, 'saved')
  service.saveToLocalStorage('extra', { apiKey: 'new-secret', label: 'kept' })
  assert.deepEqual(JSON.parse(localStorageData.get('stella_extra')), { apiKey: '', label: 'kept' })
  assert.equal(localStorageData.has('stella_advanced_settings'), false)
  assert.equal(requests[0].url, '/v1/settings')
})

test('settings store permits saving remote settings when the API key is host-managed', async () => {
  let payload
  const cache = new Map()
  const load = path => {
    if (cache.has(path)) return cache.get(path).exports
    const module = { exports: {} }
    cache.set(path, module)
    const require = specifier => {
      if (specifier === 'vue') {
        return {
          ref: value => ({ value }),
          computed: getter => ({ get value() { return getter() } }),
          watch() { return () => {} }
        }
      }
      if (specifier === 'pinia') return { defineStore: (_name, setup) => setup }
      if (specifier === '@/api/settings') {
        return { settingsService: { saveToLocalStorage() {}, updateSettings: async value => { payload = value } } }
      }
      throw new Error(`Unexpected import: ${specifier}`)
    }
    vm.runInNewContext(transpile(path), {
      module, exports: module.exports, require,
      console: { error() {} }, process: { env: {} },
      Promise, Error, Object, Array, String, Number, Boolean, JSON, Math, Date,
      Map, Set, setTimeout, clearTimeout
    }, { filename: path })
    return module.exports
  }

  const store = load('stores/settings.ts').useSettingsStore()
  assert.equal(store.isConfigValid.value, true)
  await store.saveSettings()
  assert.equal(payload.api.apiKey, '')
})

test('星图按 B4 契约请求并原样解包 nodes/edges/layout', async () => {
  const payload = {
    nodes: [{
      id: 'event-a',
      layer: 'event',
      visual_kind: 'dust',
      x: -0.77, y: -0.16, z: 0.38,
      glow_weight: 0.64,
      importance: 0.6,
      confidence: 0.8,
      retention_score: null,
      retention: 'short',
      dormant: false,
      entity_ids: ['entity-a'],
      occurred_at: '2026-10-31T00:00:00Z',
      label: '一次来源事件',
      drilldown: 'none'
    }],
    edges: [{ id: 'edge_1', kind: 'consolidation', source: 'event-a', target: 'episode-a' }],
    total_estimate: 2,
    truncated: true,
    edge_total_estimate: 1,
    edges_truncated: false,
    layout: { version: 'stable_hash_v1', semantic_proximity: false }
  }
  const env = createEnv(() => successEnvelope(payload))
  const { getConstellation } = env.load('api/constellation.ts')

  const result = await getConstellation({ roleId: 'role-a', limit: 900, includeDormant: true })

  assert.deepEqual(plain(result), payload)
  assert.equal(env.requests[0].url, '/v1/memory/constellation')
  assert.deepEqual(plain(env.requests[0].params), {
    role_id: 'role-a',
    limit: 500,
    include_dormant: true
  })
})

test('D24：星图请求不带 scope_id；旧后端的 ROLE_SCOPE_UNBOUND 原样透出', async () => {
  const env = createEnv(() => { throw failure(422, 'ROLE_SCOPE_UNBOUND') })
  const { getConstellation } = env.load('api/constellation.ts')
  const { requestFailure } = env.load('api/response.ts')

  const error = await getConstellation({ roleId: 'role-a' }).catch(e => e)
  assert.equal(requestFailure(error).code, 'ROLE_SCOPE_UNBOUND')
  assert.equal('scope_id' in env.requests[0].params, false)
})

// ---------------------------------------------------------------------------
// 世界日程 world-state（docs/API-COVERAGE.md 2026-11-05）
// ---------------------------------------------------------------------------

const worldPayload = () => ({
  role_id: 'shiroha',
  scope_id: 'wechatauto',
  now: '2026-11-05T15:10:00+08:00',
  day_key: '2026-11-05',
  season: 'autumn',
  weather: 'clear',
  day_kind: 'weekday',
  slot: 'afternoon',
  timezone_name: 'Asia/Shanghai',
  festivals: [],
  physics_facts: [],
  slot_definition: [
    { id: 'late', start: '00:00', end: '05:30' },
    { id: 'early', start: '05:30', end: '09:00' },
    { id: 'forenoon', start: '09:00', end: '12:00' },
    { id: 'noon', start: '12:00', end: '14:30' },
    { id: 'afternoon', start: '14:30', end: '17:30' },
    { id: 'evening', start: '17:30', end: '19:30' },
    { id: 'night', start: '19:30', end: '00:00' }
  ],
  current_entry: null,
  entries: [
    { entry_id: 'e1', activity_id: 'fish_empty', place: 'breakwater', place_name: '防波堤', slot: 'early',
      material: '去防波堤钓鱼，又空军了', share_value: 0.55, mood_delta: -0.08, source: 'activity_pool' },
    { entry_id: 'e2', activity_id: 'cook_fried_rice', place: 'kitchen', place_name: '厨房', slot: 'evening',
      material: '自己炒了饭', share_value: 0.4, mood_delta: 0.05, source: 'activity_pool' }
  ],
  encounters: [],
  updated_at: '2026-11-05T15:10:00+08:00',
  commitments_applied: false,
  commitment_subject: null,
  restricted_slots: [],
  restricted_label: null
})

test('世界日程走 D24 不带 scope 的路径，不带 day_key 时不发断言参数', async () => {
  const payload = worldPayload()
  const env = createEnv(() => successEnvelope(payload))
  const { getWorldState } = env.load('api/world.ts')

  const result = await getWorldState('shiroha')

  assert.deepEqual(plain(result), payload)
  assert.equal(env.requests[0].url, '/v1/roles/shiroha/world-state')
  assert.deepEqual(plain(env.requests[0].params), {})
})

test('世界日程缺角色时零请求', async () => {
  const env = createEnv(() => { throw new Error('should not be called') })
  const { getWorldState } = env.load('api/world.ts')
  await assert.rejects(() => getWorldState(''), /role_id is required/)
  assert.equal(env.requests.length, 0)
})

test('day_key 断言失败的 409 透出 current_day_key 供客户端自愈', async () => {
  const env = createEnv(() => {
    throw Object.assign(new Error('409'), {
      response: {
        status: 409,
        data: {
          success: false,
          error: { code: 'WORLD_DAY_KEY_MISMATCH', message: 'x', details: { current_day_key: '2026-11-06' } },
          meta: { request_id: 'r1' }
        }
      }
    })
  })
  const { getWorldState } = env.load('api/world.ts')
  const { requestFailure } = env.load('api/response.ts')

  const error = await getWorldState('shiroha', { dayKey: '2026-11-05' }).catch(e => e)
  assert.deepEqual(plain(env.requests[0].params), { day_key: '2026-11-05' })
  const failure = requestFailure(error)
  assert.equal(failure.code, 'WORLD_DAY_KEY_MISMATCH')
  assert.deepEqual(plain(failure.details), { current_day_key: '2026-11-06' })
})

test('无世界模型的 404 有专属错误码与文案，前端据此渲染空态而非故障', () => {
  const env = createEnv(() => successEnvelope({}))
  const { requestFailure } = env.load('api/response.ts')
  const result = requestFailure(failure(404, 'WORLD_NOT_CONFIGURED'))
  assert.equal(result.status, 404)
  assert.equal(result.code, 'WORLD_NOT_CONFIGURED')
  assert.match(result.message, /小世界/)
})

test('日程只列到当前时段：未来时段的预抽内容不提前展示', () => {
  const env = createEnv(() => successEnvelope({}))
  const { scheduleRows, remainingSlotCount } = env.load('api/world.ts')
  const state = worldPayload()
  const rows = plain(scheduleRows(state))

  // 顺序以接口 slot_definition 为准，截止于当前时段 afternoon
  assert.deepEqual(rows.map(row => row.slot.id), ['late', 'early', 'forenoon', 'noon', 'afternoon'])
  assert.deepEqual(rows.map(row => row.label), ['深夜', '清晨', '上午', '中午', '午后'])
  // 当前时段没有活动也必须保留并标为当前
  const current = rows.find(row => row.current)
  assert.equal(current.slot.id, 'afternoon')
  assert.equal(current.entries.length, 0)
  assert.deepEqual(rows.filter(row => row.past).map(row => row.slot.id), ['late', 'early', 'forenoon', 'noon'])
  // 傍晚的「自己炒了饭」还没发生，不能出现在任何一行
  assert.ok(rows.every(row => row.entries.every(entry => entry.material !== '自己炒了饭')))
  // 只告诉调用方还剩几个时段，不给内容
  assert.equal(remainingSlotCount(state), 2)
})

test('restricted_slots 标出被日子类型占用的时段；无限制时全部为普通空白', () => {
  const env = createEnv(() => successEnvelope({}))
  const { scheduleRows } = env.load('api/world.ts')

  const withoutHint = plain(scheduleRows(worldPayload()))
  assert.ok(withoutHint.every(row => row.restricted === false))

  const state = { ...worldPayload(), restricted_slots: ['early', 'forenoon', 'noon', 'afternoon'] }
  const rows = plain(scheduleRows(state))
  assert.deepEqual(rows.filter(row => row.restricted).map(row => row.slot.id), ['early', 'forenoon', 'noon', 'afternoon'])
})

test('连续空的过去时段合并成一行；有活动的行与当前时段始终单独成行', () => {
  const env = createEnv(() => successEnvelope({}))
  const { scheduleRows, compactSchedule } = env.load('api/world.ts')
  // worldPayload：early 有钓鱼，afternoon 是当前且无活动
  const groups = plain(compactSchedule(scheduleRows(worldPayload())))
  assert.deepEqual(groups.map(group => group.label), ['深夜', '清晨', '上午 – 中午', '午后'])
  assert.equal(groups[1].entries[0].material, '去防波堤钓鱼，又空军了')
  assert.equal(groups.at(-1).current, true)

  // restricted 不同的相邻空时段不能合并，否则「在学校」的说明会错挂到深夜
  const state = { ...worldPayload(), entries: [], restricted_slots: ['early', 'forenoon', 'noon', 'afternoon'] }
  const split = plain(compactSchedule(scheduleRows(state)))
  assert.deepEqual(split.map(group => [group.label, group.restricted]), [
    ['深夜', false], ['清晨 – 中午', true], ['午后', true]
  ])
})

test('D9：被跨时段活动覆盖的时段显示「还在继续」，不合并成空行；只认后端的 continuations', () => {
  const env = createEnv(() => successEnvelope({}))
  const { scheduleRows, compactSchedule } = env.load('api/world.ts')
  const fishing = { entry_id: 'fish', activity_id: 'fish_one', place: 'breakwater', place_name: '防波堤', slot: 'forenoon',
    material: '在防波堤钓了一上午', share_value: 0.6, mood_delta: 0, source: 'activity_pool', span_slots: 3 }
  const state = {
    ...worldPayload(),
    entries: [fishing],
    continuations: [
      { slot: 'noon', entry_id: 'fish', continues_from: 'forenoon' },
      { slot: 'afternoon', entry_id: 'fish', continues_from: 'forenoon' },
      // 指向不存在的条目：丢掉，不猜
      { slot: 'late', entry_id: 'missing', continues_from: 'night' }
    ]
  }
  const rows = plain(scheduleRows(state))
  assert.deepEqual(rows.map(row => row.continuation && [row.slot.id, row.continuation.from, row.continuation.entry.material]).filter(Boolean), [
    ['noon', 'forenoon', '在防波堤钓了一上午'],
    ['afternoon', 'forenoon', '在防波堤钓了一上午']
  ])
  // 过去的「还在继续」不和空时段合并
  const groups = plain(compactSchedule(scheduleRows(state)))
  assert.deepEqual(groups.map(group => [group.label, Boolean(group.continuation)]), [
    ['深夜 – 清晨', false], ['上午', false], ['中午', true], ['午后', true]
  ])

  // 旧后端没有 continuations：照旧
  assert.ok(plain(scheduleRows(worldPayload())).every(row => row.continuation === null))
  // 不按 span_slots 自己推算
  assert.ok(plain(scheduleRows({ ...state, continuations: [] })).every(row => row.continuation === null))
})

test('D9：重新生成失败时 details.slot 翻译成时段名；没有 slot 不猜', () => {
  const env = createEnv(() => successEnvelope({}))
  const { scheduleFailureSlotText } = env.load('api/world.ts')
  assert.equal(scheduleFailureSlotText({ slot: 'night', field: 'entries[0].slot' }), '模型把内容排进了已被占用或已经开始的夜里')
  assert.equal(scheduleFailureSlotText({ slot: 'evening', field: 'entries[1].material' }), '问题出在傍晚的那一条')
  assert.equal(scheduleFailureSlotText({ slot: 'festival_night' }), '问题出在festival_night的那一条')
  assert.equal(scheduleFailureSlotText({ field: 'entries[0].slot' }), '')
  assert.equal(scheduleFailureSlotText(undefined), '')
})

test('当前时段不在 slot_definition 里时只展示当前那一行，不丢弃', () => {
  const env = createEnv(() => successEnvelope({}))
  const { scheduleRows, remainingSlotCount } = env.load('api/world.ts')
  const state = { ...worldPayload(), slot: 'festival_night' }
  state.entries = [...state.entries, { entry_id: 'e9', activity_id: 'x', place: 'p', place_name: null,
    slot: 'festival_night', material: '特殊时段', share_value: 0, mood_delta: 0, source: 'festival' }]
  const rows = plain(scheduleRows(state))
  assert.equal(rows.length, 1)
  assert.equal(rows[0].slot.id, 'festival_night')
  // 未知 slot id 回退显示原值
  assert.equal(rows[0].label, 'festival_night')
  assert.equal(rows[0].entries[0].material, '特殊时段')
  assert.equal(remainingSlotCount(state), 0)
})

// ---------------------------------------------------------------------------
// 信念 stance 拆分
// ---------------------------------------------------------------------------

test('信念 stance 作为正文，confidence/evidence_ids 作元数据，未知键保留', () => {
  const env = createEnv(() => successEnvelope({}))
  const { beliefStance } = env.load('api/beliefs.ts')

  const view = plain(beliefStance({
    stance: '诗涵聊起水彩时眼睛会发光。', confidence: 0.92, evidence_ids: ['a', 'b'], mood: 'warm'
  }))
  assert.equal(view.stance, '诗涵聊起水彩时眼睛会发光。')
  assert.equal(view.confidence, 0.92)
  assert.equal(view.evidenceCount, 2)
  assert.deepEqual(view.rest, [{ key: 'mood', text: 'warm' }])

  // stance 不是字符串时回退成字段表，不丢信息
  const fallback = plain(beliefStance({ stance: { tone: 'x' } }))
  assert.equal(fallback.stance, null)
  assert.deepEqual(fallback.rest, [{ key: 'stance', text: '{"tone":"x"}' }])
})

// ---------------------------------------------------------------------------
// 联系人印象 impression
// ---------------------------------------------------------------------------

test('印象 GET 只读缓存；refresh 用 POST 显式触发，二者只带 role（D24）', async () => {
  const cached = {
    entity_id: 'wxid_alisa_lin', role_id: 'shiroha', scope_id: 'wechatauto',
    impression: null, generated_at: null, model: null, source_fact_ids: [], max_valid_from: null,
    stale: false, reason: 'not_generated'
  }
  const env = createEnv(() => successEnvelope(cached))
  const { contactsService } = env.load('api/contacts.ts')

  assert.deepEqual(plain(await contactsService.getImpression('wxid_alisa_lin', 'shiroha')), cached)
  await contactsService.refreshImpression('wxid_alisa_lin', 'shiroha')

  assert.equal(env.requests[0].method, 'GET')
  assert.equal(env.requests[0].url, '/v1/contacts/wxid_alisa_lin/impression')
  assert.deepEqual(plain(env.requests[0].params), { role_id: 'shiroha' })
  assert.equal(env.requests[1].method, 'POST')
  assert.equal(env.requests[1].url, '/v1/contacts/wxid_alisa_lin/impression/refresh')
  assert.deepEqual(plain(env.requests[1].params), { role_id: 'shiroha' })
})

test('印象生成失败的 503 原样抛出，不降级成任何文案', async () => {
  const env = createEnv(() => { throw failure(503, 'PROVIDER_UNAVAILABLE') })
  const { contactsService } = env.load('api/contacts.ts')
  const { requestFailure } = env.load('api/response.ts')
  const error = await contactsService.refreshImpression('e1', 'shiroha').catch(e => e)
  assert.equal(requestFailure(error).code, 'PROVIDER_UNAVAILABLE')
})

// ---------------------------------------------------------------------------
// 角色自身心境 companion-mood（docs/API-COVERAGE.md T4/T5）
// ---------------------------------------------------------------------------

const moodPayload = () => ({
  role_id: 'shiroha',
  day_key: '2026-11-05',
  mood: 0.21,
  band: 'neutral',
  components: { rho_carryover: 0.06, material: 0.05, world_event_delta: 0.1 },
  source: 'projected',
  drivers: [{ entry_id: '2026-11-05:fish_one:early', material: '钓上来一条小得可怜的鱼，又放回去了', delta: 0.15 }],
  expression_status: 'ready',
  expression: {
    text: '钓上来的鱼太小，还是放回去了。手里空了，心里倒挺轻。',
    source: 'llm',
    generated_at: '2026-11-05T02:00:00Z',
    source_event_ids: ['world-event-1']
  }
})

test('心境走新路径 companion-mood 与标准包络，不带任何查询参数', async () => {
  const payload = moodPayload()
  const env = createEnv(() => successEnvelope(payload))
  const { companionService } = env.load('api/companion.ts')

  assert.deepEqual(plain(await companionService.getMood('shiroha')), payload)
  assert.equal(env.requests[0].url, '/v1/roles/shiroha/companion-mood')
  assert.deepEqual(plain(env.requests[0].params), {})
})

test('心境缺角色时零请求', async () => {
  const env = createEnv(() => { throw new Error('should not be called') })
  const { companionService } = env.load('api/companion.ts')
  await assert.rejects(() => companionService.getMood(''), /role_id is required/)
  assert.equal(env.requests.length, 0)
})

test('心境表达仅 ready 且对象完整时可展示', () => {
  const env = createEnv(() => successEnvelope({}))
  const { readyMoodExpression } = env.load('api/companion.ts')
  const ready = moodPayload()
  assert.deepEqual(plain(readyMoodExpression(ready)), ready.expression)

  // 非 ready：即使后端误带了 expression 也不展示，只留 band
  for (const status of ['not_generated', 'insufficient_evidence', 'pending', 'failed']) {
    assert.equal(readyMoodExpression({ ...ready, expression_status: status, expression: null }), null, status)
    assert.equal(readyMoodExpression({ ...ready, expression_status: status }), null, `${status} with stale expression`)
  }
  assert.equal(readyMoodExpression({ ...ready, expression_status: 'unknown' }), null)

  // ready 但对象无效
  const invalid = [
    null,
    'text',
    { ...ready.expression, text: '' },
    { ...ready.expression, text: '   ' },
    { ...ready.expression, text: 42 },
    { ...ready.expression, source: 'template' },
    { ...ready.expression, generated_at: undefined },
    { ...ready.expression, source_event_ids: 'world-event-1' }
  ]
  for (const expression of invalid) {
    assert.equal(readyMoodExpression({ ...ready, expression }), null, JSON.stringify(expression))
  }

  // 旧后端未返回新字段、或心境本身缺失
  const { expression_status, expression, ...legacy } = ready
  assert.equal(readyMoodExpression(legacy), null)
  assert.equal(readyMoodExpression(null), null)
})

test('心境请求失败原样抛出，不拿表达或固定句兜底', async () => {
  const env = createEnv(() => { throw failure(500, 'INTERNAL_ERROR') })
  const { companionService } = env.load('api/companion.ts')
  const { requestFailure } = env.load('api/response.ts')
  const error = await companionService.getMood('shiroha', 'desktop').catch(e => e)
  assert.equal(requestFailure(error).status, 500)
  assert.equal(requestFailure(error).code, 'INTERNAL_ERROR')
})

test('心境档位翻译只覆盖后端三档，未知值原样显示', () => {
  const env = createEnv(() => successEnvelope({}))
  const { moodBandLabel } = env.load('api/companion.ts')
  assert.equal(moodBandLabel('positive'), '心情不错')
  assert.equal(moodBandLabel('neutral'), '心情平静')
  assert.equal(moodBandLabel('low'), '有点低落')
  assert.equal(moodBandLabel('ecstatic'), 'ecstatic')
})

// ---------------------------------------------------------------- 控制台（F6）

test('健康检查按 R4 逐项解析：缺项保持缺失，形状不符的项归 unknown，不按字符串猜状态', async () => {
  const env = createEnv(() => successEnvelope({
    api: { status: 'ok', message: '本地服务运行中', checked_at: '2026-11-08T10:45:00+08:00' },
    database: 'ok',
    llm: { status: 'error', message: '密钥无效', checked_at: null }
  }))
  const { statusService } = env.load('api/status.ts')
  const health = plain(await statusService.getHealth())
  assert.equal(env.requests[0].url, '/v1/status/health')
  assert.deepEqual(health.api, { status: 'ok', message: '本地服务运行中', checked_at: '2026-11-08T10:45:00+08:00' })
  assert.equal(health.database.status, 'unknown')
  assert.equal(health.llm.status, 'error')
  assert.equal('cache' in health, false)
  assert.equal('network' in health, false)
})

test('健康检查失败照常抛出，不再返回全 offline 冒充状态', async () => {
  const env = createEnv(() => { throw failure(503, 'SERVICE_UNAVAILABLE') })
  const { statusService } = env.load('api/status.ts')
  const error = await statusService.getHealth().catch(e => e)
  assert.equal(env.load('api/response.ts').requestFailure(error).code, 'SERVICE_UNAVAILABLE')
})

test('统计按 R5：缺字段给 null 而不是 0，不再读 calls', async () => {
  const env = createEnv(() => successEnvelope({ memories: 12, contacts: 3, calls: 999 }))
  const { statusService } = env.load('api/status.ts')
  assert.deepEqual(plain(await statusService.getStats()), {
    totalMemories: 12, totalContacts: 3, totalRoles: null, uptime: null
  })
})

test('顶栏汇总灯取已返回项中最差的；unknown、offline（未启用）与缺项不参与；读取失败为 error', () => {
  const env = createEnv(() => successEnvelope({}))
  const { summarizeHealth } = env.load('utils/console.ts')
  const item = status => ({ status, message: '', checked_at: null })
  assert.equal(summarizeHealth({ api: item('ok'), database: item('ok') }, false).status, 'ok')
  assert.equal(summarizeHealth({ api: item('ok'), cache: item('offline') }, false).status, 'ok')
  assert.equal(summarizeHealth({ api: item('ok'), network: item('warn') }, false).status, 'warn')
  assert.equal(summarizeHealth({ api: item('ok'), llm: item('error') }, false).status, 'error')
  assert.equal(summarizeHealth({ api: item('unknown') }, false).status, 'unknown')
  assert.equal(summarizeHealth(null, false).status, 'unknown')
  assert.equal(summarizeHealth({ api: item('ok') }, true).status, 'error')
})

test('入门清单：状态只来自后端字段；前置未完成标未解锁并写明第几步；第一个可做的为进行中', () => {
  const env = createEnv(() => successEnvelope({}))
  const { onboardingSteps } = env.load('utils/console.ts')
  const steps = plain(onboardingSteps({
    backend_ok: true, provider_ready: false, role_ready: false, companion_active: false, complete: false
  }))
  assert.deepEqual(steps.map(step => [step.key, step.status]), [
    ['backend', 'done'], ['provider', 'current'], ['role', 'todo'], ['companion', 'blocked']
  ])
  assert.equal(steps[3].blockedReason, '需要先完成第 2、3 步')

  const offline = plain(onboardingSteps({
    backend_ok: false, provider_ready: true, role_ready: false, companion_active: false, complete: false
  }))
  assert.deepEqual(offline.map(step => step.status), ['current', 'done', 'blocked', 'blocked'])
  assert.equal(offline[2].blockedReason, '需要先完成第 1 步')
})

test('入门完成后不退回入门页：失效的步骤变成控制台提醒；未完成时没有提醒', () => {
  const env = createEnv(() => successEnvelope({}))
  const { consoleReminders } = env.load('utils/console.ts')
  const degraded = { backend_ok: true, provider_ready: false, role_ready: true, companion_active: true, complete: true }
  assert.deepEqual(plain(consoleReminders(degraded)).map(item => item.key), ['provider'])
  assert.deepEqual(plain(consoleReminders({ ...degraded, complete: false })), [])
})

test('使用中的供应商：有 active 字段取被标出的那一个；全无 active 字段视为未知，不拿第一个顶替', async () => {
  for (const [providers, expected] of [
    [[{ id: 'a', active: false }, { id: 'b', active: true }], 'b'],
    [[{ id: 'a', active: false }], null],
    [[{ id: 'a', enabled: true }], undefined]
  ]) {
    const env = createEnv(() => successEnvelope({ providers }))
    const { settingsService } = env.load('api/settings.ts')
    const snapshot = await settingsService.getActiveProvider()
    assert.equal(snapshot.active ? snapshot.active.id : snapshot.active, expected)
    assert.equal(snapshot.total, providers.length)
  }
})

test('最近日志合并运行与操作两类，不符合 N6 契约的条目丢弃并计数', async () => {
  const env = createEnv(() => successEnvelope({
    items: [
      { id: 3, occurred_at: '2026-11-08T10:00:00+08:00', stream: 'runtime', source: 'core', level: 'error', message: '失败', detail: {} },
      { id: 2, occurred_at: '2026-11-08T09:00:00+08:00', stream: 'audit', action: 'memory_search', detail: {} },
      { id: 1, occurredAt: '2026-11-08T08:00:00+08:00', action: 'memory_search', detail: {} }
    ],
    total: 3
  }))
  const { diagnosticsService, auditActionLabel } = env.load('api/diagnostics.ts')
  const page = plain(await diagnosticsService.listRecentLogs(5))
  assert.deepEqual(plain(env.requests[0].params), { page: 1, pageSize: 5 })
  assert.deepEqual(page.items.map(item => item.stream), ['runtime', 'audit'])
  assert.equal(page.rejected, 1)
  assert.equal(auditActionLabel('memory_search'), '检索记忆')
  assert.equal(auditActionLabel('unknown_action'), 'unknown_action')
})

test('桌面端 origin（N7 契约 §2）：axios baseURL 与 fetch URL 都是 origin + /api，endpoints 自带 /v1，不重复', async () => {
  const env = createEnv(() => successEnvelope({}))
  const { apiClient, setApiOriginFromDesktopHost } = env.load('api/client.ts')
  assert.equal(apiClient.url('/v1/diagnostics/logs/stream'), '/api/v1/diagnostics/logs/stream', '浏览器里仍走同源 /api')

  setApiOriginFromDesktopHost('http://127.0.0.1:49152')
  assert.equal(apiClient.client.defaults.baseURL, 'http://127.0.0.1:49152/api')
  assert.equal(apiClient.url('/v1/diagnostics/logs/stream'), 'http://127.0.0.1:49152/api/v1/diagnostics/logs/stream')
  assert.doesNotMatch(apiClient.url('/v1/settings'), /\/v1\/v1\//)

  setApiOriginFromDesktopHost('http://127.0.0.1:50000/')
  assert.equal(apiClient.url('/v1/settings'), 'http://127.0.0.1:50000/api/v1/settings', '末尾斜杠不产生 //')

  setApiOriginFromDesktopHost(null)
  assert.equal(apiClient.url('/v1/settings'), '/api/v1/settings')
})

test('sidecar 进程错误（N7 契约 §3）：17 个稳定错误码都有专门的中文恢复提示，未登记的给通用提示', async () => {
  const fixtures = await readFile(new URL('../src-tauri/tests/sidecar-error-fixtures.jsonl', import.meta.url), 'utf8')
  const codes = fixtures.split('\n').filter(line => line.trim()).map(line => JSON.parse(line).error.code)
  assert.equal(codes.length, 17)

  const env = createEnv(() => successEnvelope({}))
  const { backendFailureHint, SIDECAR_ERROR_CODES } = env.load('utils/backendErrors.ts')
  assert.deepEqual([...SIDECAR_ERROR_CODES].sort(), [...codes].sort(), '前端对照表与契约 fixture 的错误码要一一对应')
  const fallback = backendFailureHint('NOT_A_REAL_CODE')
  for (const code of codes) {
    const hint = backendFailureHint(code)
    assert.notDeepEqual(hint, fallback, `${code} 落到了通用提示`)
    assert.ok(hint.title && hint.actions.length, `${code} 缺少标题或操作`)
  }
  // 数据损坏不提供自动清库：提示里只引导用户处理数据目录
  const damaged = backendFailureHint('ACTIVE_ROLE_INVALID')
  assert.equal(damaged.showDataDir, true)
  assert.ok(damaged.actions.some(action => action.includes('不会自动清理')))
  // 宿主自己的判定（EOF / 非 0 退出、协议非法）也有提示
  for (const code of ['HOST_SIDECAR_EXITED', 'HOST_PROTOCOL_INVALID', 'HOST_READY_TIMEOUT', 'HOST_SPAWN_FAILED']) {
    assert.notDeepEqual(backendFailureHint(code), fallback, code)
  }
})

test('运行日志事件名的中文对照与 DIAGNOSTICS-LOGS-CONTRACT.md 的清单逐项一致；未登记的原样显示', async () => {
  const contract = await readFile(new URL('../../docs/DIAGNOSTICS-LOGS-CONTRACT.md', import.meta.url), 'utf8')
  const block = contract.split('<!-- runtime-event-names:start -->')[1]?.split('<!-- runtime-event-names:end -->')[0]
  assert.ok(block, '契约里找不到事件名清单的标记')
  const names = [...block.matchAll(/`([a-z0-9_]+)`/g)].map(match => match[1]).sort()
  assert.ok(names.length >= 80, `清单只解析出 ${names.length} 项`)

  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { RUNTIME_EVENT_LABELS, runtimeEventLabel } = env.load('api/logEventLabels.ts')
  assert.deepEqual(Object.keys(RUNTIME_EVENT_LABELS).sort(), names, '对照表要与契约清单完全一致：后端增删事件名时两边一起改')
  for (const name of names) assert.match(RUNTIME_EVENT_LABELS[name], /\p{Script=Han}/u, `${name} 没有中文`)
  assert.equal(runtimeEventLabel('stella_service_started'), '服务已启动')
  assert.equal(runtimeEventLabel('not_in_contract'), 'not_in_contract')

  const { describeLogEntry, auditActionLabel } = env.load('api/diagnostics.ts')
  const base = { id: 1, occurred_at: '2026-11-11T12:00:00+08:00', detail: {} }
  assert.equal(describeLogEntry({ ...base, stream: 'runtime', source: 'core', level: 'warn', message: 'stella_capability_not_ready' }).message, '能力未就绪')
  assert.equal(describeLogEntry({ ...base, stream: 'runtime', source: 'core', level: 'info', message: 'brand_new_event' }).message, 'brand_new_event')
  assert.equal(auditActionLabel('redacted'), '已隐藏的操作')
})

test('D13：操作日志动作的中文对照与契约 audit-actions 清单逐项一致', async () => {
  const contract = await readFile(new URL('../../docs/DIAGNOSTICS-LOGS-CONTRACT.md', import.meta.url), 'utf8')
  const block = contract.split('<!-- audit-actions:start -->')[1]?.split('<!-- audit-actions:end -->')[0]
  assert.ok(block, '契约里找不到动作清单的标记')
  const names = [...block.matchAll(/`([a-z0-9_]+)`/g)].map(match => match[1]).sort()
  assert.ok(names.length >= 89, `清单只解析出 ${names.length} 项`)
  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { AUDIT_ACTION_LABELS } = env.load('api/logEventLabels.ts')
  assert.deepEqual(Object.keys(AUDIT_ACTION_LABELS).sort(), names, '对照表要与契约清单完全一致')
  const { auditActionLabel } = env.load('api/diagnostics.ts')
  for (const name of names) assert.match(auditActionLabel(name), /\p{Script=Han}/u, `${name} 没有中文`)
})

test('G28 / K30：发送失败与核对的日志行写出停在哪一步、哪项检查、核对结果；操作日志同样补上', () => {
  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { describeLogEntry } = env.load('api/diagnostics.ts')
  const base = { id: 1, occurred_at: '2026-12-01T09:18:29+08:00', stream: 'runtime', source: 'channel', level: 'warn', request_id: null }
  assert.equal(describeLogEntry({ ...base, message: 'wechat_send_unconfirmed', detail: { reason: 'timeout', last_step: 'readback' } }).message,
    '微信发送结果不明 · 发送超时 · 停在「读回核对」')
  assert.equal(describeLogEntry({ ...base, message: 'wechat_send_reconciled', detail: { outcome: 'not_sent', reason: 'input_empty' } }).message,
    '核对了结果不明的发送 · 未发出 · 输入框是空的')
  const audit = describeLogEntry({ id: 2, occurred_at: base.occurred_at, stream: 'audit', action: 'wechat_send_reconciled', detail: { outcome: 'landed', reason: 'readback' } })
  assert.match(audit.message, / · 已发出 · 在消息库里读到了这条$/)
})

test('G29 / K35：主动消息连续失败、被隐藏的记忆提取失败在日志行里写成一句话；没有可用 detail 时沿用事件名', () => {
  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { describeLogEntry } = env.load('api/diagnostics.ts')
  const base = { id: 1, occurred_at: '2026-12-02T10:00:00+08:00', stream: 'runtime', source: 'core', level: 'warn', request_id: null }
  assert.match(describeLogEntry({ ...base, message: 'proactive_snapshot_skipped', detail: { reason: 'global_delivery_failure_circuit' } }).message,
    /^主动消息连续失败，暂停一会儿再试$/)
  assert.equal(describeLogEntry({ ...base, message: 'runtime_event_redacted', detail: { step: 'memory_extraction' } }).message, '记忆提取失败，稍后会重试')
  assert.equal(describeLogEntry({ ...base, message: 'runtime_event_redacted', detail: {} }).message, '已隐藏的运行事件')
})

test('G29 / D24 §7.4：记忆来源写成「私聊」「群『名』」，去重；没有 origins 的旧后端不显示', () => {
  const env = createEnv(() => successEnvelope({}))
  const { memoryOriginLabels } = env.load('utils/memoryPresentation.ts')
  assert.deepEqual(plain(memoryOriginLabels([
    { conversation_kind: 'private', label: '私聊' },
    { conversation_kind: 'group', label: '海边读书会' },
    { conversation_kind: 'group', label: '海边读书会' },
    { conversation_kind: 'group', label: '一个群' }
  ])), ['私聊', '群「海边读书会」', '一个群'])
  assert.deepEqual(plain(memoryOriginLabels(undefined)), [])
  assert.deepEqual(plain(memoryOriginLabels([{ conversation_kind: 'channel', label: 'x' }])), [], '不认识的来源类型不猜')
})

test('G29 / D24 §6.1：迁移失败时角色数据接口的 503 按 details.reason_code 写「数据升级没完成」；普通 503 不受影响', () => {
  const env = createEnv(() => successEnvelope({}))
  const { requestFailure } = env.load('api/response.ts')
  const upgrade = Object.assign(new Error('503'), { response: { status: 503, data: { success: false,
    error: { code: 'SERVICE_UNAVAILABLE', message: 'x', details: { reason_code: 'DATA_UPGRADE_FAILED' } }, meta: { request_id: 'r1' } } } })
  const value = requestFailure(upgrade)
  assert.equal(value.code, 'SERVICE_UNAVAILABLE')
  assert.match(value.message, /数据升级没完成/)
  assert.match(value.hint, /重启 Stella/)
  assert.doesNotMatch(requestFailure(failure(503, 'SERVICE_UNAVAILABLE')).message, /数据升级/)
})

test('D13：生成链失败的日志行写出第几步和出错字段的中文；解析不了的路径原样显示', () => {
  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { describeLogEntry } = env.load('api/diagnostics.ts')
  const { describeFieldPath, aiFailureStepLabel } = env.load('api/logEventLabels.ts')
  const base = { id: 1, occurred_at: '2026-11-25T12:00:00+08:00', stream: 'runtime', source: 'api', level: 'warn', request_id: null }
  const rejected = describeLogEntry({ ...base, message: 'generation_candidate_rejected',
    detail: { step: 'festivals', error_code: 'GENERATION_CANDIDATE_INVALID', field: 'special_periods[1].calendar', attempt: 2 } })
  assert.equal(rejected.message, '生成的候选没通过校验 · 第 8 步 节日与特殊时期 · 特殊时期第 2 段的日期')
  assert.equal(describeLogEntry({ ...base, message: 'generation_failed', detail: { step: 'tone', error_code: 'UPSTREAM_TIMEOUT' } }).message,
    '生成失败 · 第 5 步 语气范例')
  assert.equal(describeLogEntry({ ...base, message: 'notebook_ai_failed', detail: { step: 'identity' } }).message, '笔记本 AI 失败 · 笔记本 · 她是谁')
  assert.equal(describeLogEntry({ ...base, message: 'notebook_ai_failed', detail: { step: 'reverse' } }).message, '笔记本 AI 失败 · 笔记本 · 整理成笔记')
  const label = key => ({ people: '身边的人', traits: '特点' })[key] ?? key
  assert.equal(describeFieldPath('people[0].traits[2]', label), '身边的人第 1 位的特点第 3 项')
  assert.equal(describeFieldPath('a..b', label), 'a的b')
  assert.equal(describeFieldPath('[0]', label), '[0]')
  assert.equal(describeFieldPath('a b', label), 'a b')
  assert.equal(aiFailureStepLabel('generation_failed', 'unknown_step'), 'unknown_step')
  assert.equal(aiFailureStepLabel('generation_failed', undefined), null)
})

test('日志筛选参数交给后端：空值不传，level 逗号分隔，source=audit 时不带 level；before_id 透传', async () => {
  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { diagnosticsService, logQueryParams } = env.load('api/diagnostics.ts')
  assert.deepEqual(plain(logQueryParams({})), {})
  assert.deepEqual(plain(logQueryParams({ source: 'runtime', levels: ['warn', 'error'], q: '  429 ' })), { source: 'runtime', level: 'warn,error', q: '429' })
  assert.deepEqual(plain(logQueryParams({ source: 'audit', levels: ['info'] })), { source: 'audit' })
  await diagnosticsService.listLogs({ levels: ['error'] }, { pageSize: 100, beforeId: 42 })
  assert.deepEqual(plain(env.requests[0].params), { page: 1, pageSize: 100, level: 'error', before_id: 42 })
})

test('SSE data 解析：合契约的条目解析，非 JSON 或不合契约返回 null', () => {
  const env = createEnv(() => successEnvelope({}))
  const { parseLogEvent } = env.load('api/diagnostics.ts')
  const entry = parseLogEvent(JSON.stringify({ id: 9, occurred_at: '2026-11-08T10:00:00+08:00', stream: 'audit', action: 'memory_search', detail: {} }))
  assert.equal(entry.id, 9)
  assert.equal(parseLogEvent('not json'), null)
  assert.equal(parseLogEvent(JSON.stringify({ id: 1, occurredAt: 'x', action: 'memory_search' })), null)
})

test('自检按 F8 补充逐项解析；现有后端 {checks: {database: "ok"}} 的形状不猜状态，整体计为不合契约', async () => {
  const target = createEnv(() => successEnvelope({
    ran_at: '2026-11-08T10:00:00+08:00', local_only: true,
    checks: [
      { key: 'database', label: '数据库读写', status: 'ok', message: '正常', suggestion: null },
      { key: 'disk', label: '磁盘', status: 'warn', message: '剩余 3 GB', suggestion: '清理旧备份' },
      { key: 'bad', status: 'fine' }
    ]
  }))
  const result = plain(await target.load('api/diagnostics.ts').diagnosticsService.runSelfCheck())
  assert.equal(target.requests[0].method, 'POST')
  assert.equal(result.localOnly, true)
  assert.deepEqual(result.checks.map(check => check.status), ['ok', 'warn'])
  assert.equal(result.rejected, 1)

  const legacy = createEnv(() => successEnvelope({ checks: { database: 'ok', runtime: 'connected' }, local_only: true }))
  const old = plain(await legacy.load('api/diagnostics.ts').diagnosticsService.runSelfCheck())
  assert.deepEqual(old.checks, [])
  assert.equal(old.rejected, 2)
})

test('设置页读取 R6 逐项状态：缺 advanced_status 为 null（状态未知），不当作已生效；保存只提交 advanced', async () => {
  const withStatus = createEnv(() => successEnvelope({
    api: { baseUrl: 'http://127.0.0.1:8765', apiKey: '', apiKeyConfigured: false, timeout: 30000, retryAttempts: 2 },
    advanced: { logLevel: 'warn', enableCache: false, cacheTTL: 60, enableMetrics: false, autoBackup: true },
    advanced_status: {
      logLevel: { applied: true, requires_restart: false, supported: true },
      enableCache: { applied: false, requires_restart: false, supported: false },
      autoBackup: { applied: 'yes' }
    }
  }))
  const { settingsService } = withStatus.load('api/settings.ts')
  const snapshot = plain(await settingsService.getPreferences())
  assert.equal(snapshot.connection.apiKeyConfigured, false)
  assert.equal(snapshot.advanced.logLevel, 'warn')
  assert.equal(snapshot.advancedStatus.enableCache.supported, false)
  assert.equal('autoBackup' in snapshot.advancedStatus, false, '形状不对的项按未知处理')

  const legacy = createEnv(() => successEnvelope({ api: {}, advanced: {}, applied: false, requires_restart: true }))
  assert.equal((await legacy.load('api/settings.ts').settingsService.getPreferences()).advancedStatus, null)

  const save = createEnv(() => successEnvelope({ advanced: { autoBackup: false }, applied: false, requires_restart: true }))
  const saved = plain(await save.load('api/settings.ts').settingsService.saveAdvanced({ autoBackup: false }))
  assert.deepEqual(plain(save.requests[0].body), { advanced: { autoBackup: false } })
  assert.equal(saved.outcome.requiresRestart, true)
  assert.equal(saved.advancedStatus, null)
})

test('备份按后端真实形状解析（backup_id / timestamp），kind 未知时为 null；列表失败照常抛出', async () => {
  const env = createEnv(() => successEnvelope({
    backups: [
      { backup_id: 'stella-20261107-150000-1a2b3c4d', timestamp: '2026-11-07T23:00:00+08:00', backup_size_bytes: 10, notes: null, kind: 'auto' },
      { backup_id: 'stella-20261106-021500', timestamp: '2026-11-06T02:15:00Z', backup_size_bytes: 9 },
      { id: 'legacy-shape' }
    ],
    count: 3
  }))
  const list = plain(await env.load('api/backup.ts').backupService.listBackups())
  assert.deepEqual(list.map(item => item.kind), ['auto', null])

  const failing = createEnv(() => { throw Object.assign(new Error('x'), { response: { status: 503, data: { success: false, error: { code: 'CORE_UNAVAILABLE' } } } }) })
  await assert.rejects(() => failing.load('api/backup.ts').backupService.listBackups())
})

test('重启：202 + job_id 后轮询到终态，成功后重读系统状态；失败保留 rolled_back 供页面说明', async () => {
  for (const [final, phase] of [
    [{ status: 'succeeded', stage: 'done', stage_label: '已完成' }, 'succeeded'],
    [{ status: 'failed', stage: 'reloading', stage_label: '正在按新配置加载', error: { code: 'RESTART_FAILED' }, rolled_back: true }, 'failed']
  ]) {
    const env = createEnv(request => {
      if (request.url === '/v1/system/restart') return successEnvelope({ job_id: 'job-1', estimated_seconds: 3 })
      if (request.url === '/v1/system/jobs/job-1') return successEnvelope({ job_id: 'job-1', ...final })
      if (request.url === '/v1/system/state') {
        return successEnvelope({ active_role_id: 'r', onboarding: {}, pending_restart: [], last_backup_at: null })
      }
      return successEnvelope({})
    })
    const { useSystemStore } = env.load('stores/system.ts')
    const store = useSystemStore()
    assert.equal(await store.restart(), phase)
    assert.equal(store.restartPhase.value, phase)
    assert.equal(store.restartEstimate.value, 3)
    assert.equal(store.restartJob.value.rolled_back, final.rolled_back)
    assert.equal(env.requests[0].method, 'POST')
    assert.ok(env.requests.some(request => request.url === '/v1/system/state'))
  }
})

test('重启请求本身失败时记录错误，不进入轮询', async () => {
  const env = createEnv(() => { throw failure(404, 'NOT_FOUND') })
  const { useSystemStore } = env.load('stores/system.ts')
  const store = useSystemStore()
  assert.equal(await store.restart(), 'failed')
  assert.equal(store.restartError.value.status, 404)
  assert.equal(env.requests.some(request => request.url.startsWith('/v1/system/jobs/')), false)
})

// ---------------------------------------------------------------- 角色库与切换伴侣（F9，N2 契约）

const registryRole = (role_id, status, extra = {}) => ({
  role_id, name: `角色${role_id}`, version: '1.0.0', author: 'a', description: '', source: 'imported', status,
  editable: true, package_available: status !== 'retained', data_state: status === 'retained' ? 'retained_locked' : 'available',
  validation_issues: [], pending_restart: false, assets: { avatar: null, illustration: null }, ...extra
})

test('注册表按契约分页参数请求，原样解包 items 与 active_role_id', async () => {
  const env = createEnv(() => successEnvelope({ items: [registryRole('a', 'active')], total: 1, page: 1, pageSize: 100, active_role_id: 'a' }))
  const { rolesService } = env.load('api/roles.ts')
  const registry = plain(await rolesService.listRegistry())
  assert.equal(env.requests[0].url, '/v1/roles')
  assert.deepEqual(plain(env.requests[0].params), { page: 1, pageSize: 100 })
  assert.equal(registry.active_role_id, 'a')
  assert.equal(registry.items[0].status, 'active')
})

test('删除默认 preserve；purge 才带 confirm_role_id', async () => {
  const env = createEnv(() => successEnvelope({ role_id: 'x', package_deleted: true, data_retained: true, role_id_reserved: true }))
  const { rolesService } = env.load('api/roles.ts')
  await rolesService.deleteRole('x')
  await rolesService.deleteRole('x', 'purge', 'x')
  assert.equal(env.requests[0].method, 'DELETE')
  assert.equal(env.requests[0].url, '/v1/roles/x')
  assert.deepEqual(plain(env.requests[0].params), { data_policy: 'preserve' })
  assert.deepEqual(plain(env.requests[1].params), { data_policy: 'purge', confirm_role_id: 'x' })
})

test('导入用 multipart；恢复保留数据时同时提交 restore_retained_data 与 confirm_role_id', async () => {
  const env = createEnv(() => successEnvelope({ role_id: 'old', status: 'inactive', package_restored: true, data_retained: true }))
  const { rolesService } = env.load('api/roles.ts')
  const file = new File(['x'], 'old.stella')
  await rolesService.importPackage(file)
  await rolesService.importPackage(file, { restoreRetainedData: true, confirmRoleId: 'old' })
  const plainForm = env.requests[0].body
  assert.equal(env.requests[0].url, '/v1/roles/import')
  assert.equal(plainForm.get('file').name, 'old.stella')
  assert.equal(plainForm.has('restore_retained_data'), false)
  assert.equal(env.requests[1].body.get('restore_retained_data'), 'true')
  assert.equal(env.requests[1].body.get('confirm_role_id'), 'old')
  // D30：大包导入不受默认 30 秒时限
  assert.equal(env.requests[0].timeout, 10 * 60 * 1000)
  // 不显式声明 multipart 时，客户端默认的 JSON Content-Type 会让 axios 把 FormData 转成 JSON
  assert.equal(env.requests[0].headers['Content-Type'], 'multipart/form-data')
})

test('启用成功：轮询任务到 succeeded 后重读注册表，active 以后端为准', async () => {
  let activeId = 'a'
  const env = createEnv(request => {
    if (request.url === '/v1/roles/b/activate') return successEnvelope({ job_id: 'job-9', estimated_seconds: 4 })
    if (request.url === '/v1/system/jobs/job-9') {
      activeId = 'b'
      return successEnvelope({ job_id: 'job-9', kind: 'role_activation', status: 'succeeded', stage: 'completed', stage_label: '现在陪着你的是b' })
    }
    if (request.url === '/v1/roles') {
      return successEnvelope({ items: [registryRole('a', activeId === 'a' ? 'active' : 'inactive'), registryRole('b', activeId === 'b' ? 'active' : 'inactive')], total: 2, active_role_id: activeId })
    }
    return successEnvelope({})
  })
  const { useRolesStore } = env.load('stores/roles.ts')
  const store = useRolesStore()
  await store.load()
  assert.equal(await store.activate('b'), 'succeeded')
  assert.equal(store.activationPrevious.value, 'a')
  assert.equal(store.activationEstimate.value, 4)
  assert.equal(store.activeRoleId.value, 'b')
  assert.equal(store.activationJob.value.stage_label, '现在陪着你的是b')
})

test('启用失败：任务失败保留 rolled_back 与错误码；任务创建前被拒绝时保留 details 供页面列出渠道', async () => {
  const failing = createEnv(request => {
    if (request.url === '/v1/roles/b/activate') return successEnvelope({ job_id: 'job-1', estimated_seconds: 3 })
    if (request.url === '/v1/system/jobs/job-1') {
      return successEnvelope({ job_id: 'job-1', status: 'failed', stage: 'failed', stage_label: '角色切换失败，已恢复原角色', error: { code: 'ROLE_SWITCH_FAILED' }, rolled_back: true })
    }
    return successEnvelope({ items: [], total: 0, active_role_id: 'a' })
  })
  const store = failing.load('stores/roles.ts').useRolesStore()
  assert.equal(await store.activate('b'), 'failed')
  assert.equal(store.activationJob.value.rolled_back, true)
  assert.equal(store.activationJob.value.error.code, 'ROLE_SWITCH_FAILED')

  const channels = [{ channel_id: 'wechat-1', channel_kind: 'wechatpadpro', reason_code: 'INBOUND_REPLAY_UNAVAILABLE', message: '不能暂存' }]
  const rejected = createEnv(request => {
    if (request.url === '/v1/roles/b/activate') {
      throw Object.assign(new Error('409'), {
        response: { status: 409, data: { success: false, error: { code: 'ROLE_SWITCH_UNSUPPORTED', message: 'x', details: { blocked_channels: channels } }, meta: { request_id: 'r' } } }
      })
    }
    return successEnvelope({ items: [], total: 0, active_role_id: 'a' })
  })
  const store2 = rejected.load('stores/roles.ts').useRolesStore()
  assert.equal(await store2.activate('b'), 'failed')
  assert.equal(store2.activationError.value.code, 'ROLE_SWITCH_UNSUPPORTED')
  assert.deepEqual(plain(store2.activationError.value.details.blocked_channels), channels)
  assert.equal(rejected.requests.some(request => request.url.startsWith('/v1/system/jobs/')), false)
})

test('显示名只取注册表；注册表里没有的角色显示 role_id，不猜名字', async () => {
  const env = createEnv(() => successEnvelope({ items: [registryRole('a', 'active', { name: '白羽' })], total: 1, active_role_id: 'a' }))
  const store = env.load('stores/roles.ts').useRolesStore()
  await store.load()
  assert.equal(store.display('a').name, '白羽')
  assert.equal(store.display('ghost').name, 'ghost')
  assert.equal(store.display('a').avatar, null)
})

test('N2 新错误码都登记了中文文案', () => {
  const env = createEnv(() => successEnvelope({}))
  const { ERROR_CODE_COPY } = env.load('api/errors.ts')
  for (const code of [
    'ROLE_NOT_FOUND', 'SETUP_REQUIRED', 'ROLE_ACTIVE', 'RESTART_IN_PROGRESS', 'ROLE_DRAFT_CANNOT_ACTIVATE', 'ROLE_RETAINED_CANNOT_ACTIVATE',
    'ROLE_PACKAGE_INVALID', 'ROLE_SWITCH_UNSUPPORTED', 'ROLE_BUNDLED_CANNOT_DELETE', 'ROLE_ID_RESERVED',
    'ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED', 'ROLE_DATA_PURGE_CONFIRMATION_REQUIRED', 'ROLE_SWITCH_FAILED',
    'ROLE_SWITCH_ROLLBACK_FAILED', 'ROLE_SWITCH_DRAIN_TIMEOUT', 'JOB_NOT_FOUND',
    // D30（K71）表情随角色包
    'ROLE_PACKAGE_STICKERS_TOO_LARGE', 'STORAGE_INSUFFICIENT'
  ]) {
    assert.ok(ERROR_CODE_COPY[code]?.message, `${code} 未登记`)
  }
})

// ---------------------------------------------------------------- 角色工作室（F10，docs/ROLE-STUDIO-API-CONTRACT.md）

test('人设用 text、说话方式用 content，前端统一成 content；保存照实返回 applied / requires_restart / unchanged', async () => {
  const env = createEnv(request => {
    if (request.method === 'GET') return successEnvelope({ text: '人设', version: 'sha256:a', last_modified: null })
    if (request.url.endsWith('/persona/update')) {
      return successEnvelope({ text: request.body.text, version: 'sha256:b', last_modified: '2026-11-10T12:00:00+08:00', applied: false, requires_restart: true, pending_revision: 'r' })
    }
    return successEnvelope({ content: request.body.content, version: 'sha256:c', last_modified: null, applied: false, requires_restart: true, unchanged: true })
  })
  const { roleStudioService } = env.load('api/roleStudio.ts')
  assert.deepEqual(plain(await roleStudioService.getDoc('star viewer', 'persona')), { content: '人设', version: 'sha256:a', last_modified: null })
  assert.equal(env.requests[0].url, '/v1/roles/star%20viewer/persona')

  const persona = await roleStudioService.updateDoc('r', 'persona', '新人设', 'sha256:a')
  assert.deepEqual(plain(env.requests[1].body), { text: '新人设', version: 'sha256:a' })
  assert.equal(persona.version, 'sha256:b')
  assert.equal(persona.requires_restart, true)
  assert.equal(persona.unchanged, false)

  const style = await roleStudioService.updateDoc('r', 'speaking-style', 'rules: x', 'sha256:a')
  assert.deepEqual(plain(env.requests[2].body), { content: 'rules: x', version: 'sha256:a' })
  assert.equal(env.requests[2].url, '/v1/roles/r/speaking-style/update')
  assert.equal(style.unchanged, true)
})

test('世界文件不带版本；素材上传是 multipart 且带 type；草稿与 finalize 走契约路径', async () => {
  const env = createEnv(() => successEnvelope({}))
  const { roleStudioService } = env.load('api/roleStudio.ts')
  await roleStudioService.updateWorldFile('r', 'schedule', 'slot_definition: []')
  assert.equal(env.requests[0].url, '/v1/roles/r/world/schedule/update')
  assert.deepEqual(plain(env.requests[0].body), { content: 'slot_definition: []' })

  await roleStudioService.uploadAsset('r', 'avatar', new Blob(['x'], { type: 'image/webp' }))
  assert.equal(env.requests[1].url, '/v1/roles/r/assets/upload')
  assert.equal(env.requests[1].headers['Content-Type'], 'multipart/form-data')
  assert.equal(env.requests[1].body.get('type'), 'avatar')
  assert.equal(env.requests[1].body.get('file').name, 'avatar.webp')

  await roleStudioService.checkRoleId('star-viewer')
  assert.deepEqual(plain(env.requests[2].params), { role_id: 'star-viewer' })
  await roleStudioService.createDraft({ name: '星见', role_id: 'star-viewer' })
  assert.equal(env.requests[3].method, 'POST')
  assert.equal(env.requests[3].url, '/v1/roles')
  await roleStudioService.finalize('star-viewer')
  assert.equal(env.requests[4].url, '/v1/roles/star-viewer/finalize')
  await roleStudioService.patchRole('r', { name: '新名字' })
  assert.equal(env.requests[5].method, 'PATCH')
})

test('供应商测试请求的超时比后端 30 秒的生成测试长（≥ 35 秒），两个入口都单独设置', async () => {
  const env = createEnv(() => successEnvelope({ reachable: true, generation_ok: true, models: [] }))
  const { settingsService, PROVIDER_TEST_TIMEOUT_MS } = env.load('api/settings.ts')
  assert.ok(PROVIDER_TEST_TIMEOUT_MS >= 35000)
  await settingsService.testProvider('p1', 'generation')
  await settingsService.testProviderDraft({ endpoint: 'https://x.invalid/v1', mode: 'generation', selected_model: 'm' })
  assert.deepEqual(env.requests.map(item => [item.method, item.url.endsWith('/test'), item.timeout]),
    [['POST', true, PROVIDER_TEST_TIMEOUT_MS], ['POST', true, PROVIDER_TEST_TIMEOUT_MS]])
})

test('N11：表情库前端文案——超过 50 个整批不开始、导入汇总、标签校验、中文词表与契约一致', async () => {
  const env = createEnv(() => successEnvelope({}))
  const stickers = env.load('api/stickers.ts')
  assert.equal(stickers.batchProblem(50), null)
  assert.equal(stickers.batchProblem(63), '一次最多 50 个，这次拖了 63 个。请分批导入。')

  const summary = stickers.summarizeImport([
    { index: 0, status: 'imported', send_mode: 'sticker' }, { index: 1, status: 'imported', send_mode: 'image' },
    { index: 2, status: 'imported', send_mode: 'untagged' }, { index: 3, status: 'duplicate' },
    { index: 4, status: 'collect_only', collect_reason: 'animated_webp' }, { index: 5, status: 'rejected', reason_code: 'STICKER_EMPTY' }
  ])
  assert.equal(stickers.summaryText(summary), '2 张能发（其中 1 张静态图以图片发出），1 张待打标签，1 张只能收藏，1 张重复，1 张被拒')
  assert.equal(stickers.importItemText({ index: 0, status: 'rejected', reason_code: 'STICKER_EMPTY' }), '被拒：文件是空的')
  assert.equal(stickers.importItemText({ index: 0, status: 'rejected', reason_code: 'NEW_CODE' }), '被拒：NEW_CODE')
  assert.equal(stickers.importItemText({ index: 0, status: 'collect_only', collect_reason: 'animated_webp' }), '只能收藏：动图 WebP，微信不能当表情发')
  assert.equal(stickers.importItemText({ index: 0, status: 'imported', send_mode: 'untagged', tagging: 'image_unsupported' }),
    '已入库 · 待打标签，供应商不能看图，需要手动打标签')
  assert.equal(stickers.sendModeText({ send_mode: 'sticker', collect_reason: null, enabled: false }), '已停用')

  assert.deepEqual([...stickers.normalizeTags('挥手、猫, 猫，\n 早安 ')], ['挥手', '猫', '早安'])
  assert.equal(stickers.tagsProblem(['一二三四五六七八九十一二三']), '每个标签 1–12 个字，不能换行')
  assert.equal(stickers.tagsProblem(Array.from({ length: 9 }, (_, i) => `t${i}`)), '标签最多 8 个')
  assert.equal(stickers.tagsProblem(['挥手']), null)

  // 词表：英文枚举与契约 §2.1 的表逐项一致，中文按所在词表显示（场景「撒娇」是 acting_cute）
  const contract = await readFile(new URL('../../docs/N11-STICKER-LIBRARY-CONTRACT.md', import.meta.url), 'utf8')
  const table = contract.split('### 2.1 词表')[1].split('- 每张最多')[0]
  const cells = table.split(/\r?\n/).filter(line => line.startsWith('| `') || line.startsWith('| |'))
    .map(line => line.split('|').slice(1, -1).map(cell => cell.trim()))
  const pick = (code, label) => cells.filter(row => row[code]).map(row => [row[code].replaceAll('`', ''), row[label]])
  const emotions = Object.fromEntries(pick(0, 1))
  const scenes = Object.fromEntries(pick(3, 4))
  assert.equal(Object.keys(emotions).length, 12)
  assert.equal(Object.keys(scenes).length, 11)
  assert.deepEqual(plain(stickers.EMOTION_LABELS), emotions)
  assert.deepEqual(plain(stickers.SCENE_LABELS), scenes)
})

test('D26 / G33：自然收尾的三条操作日志在列表里按 detail 写成一句话；认不出的原因沿用动作名', () => {
  const env = createEnv(() => successEnvelope({ items: [], total: 0 }))
  const { describeLogEntry } = env.load('api/diagnostics.ts')
  const base = { id: 1, occurred_at: '2026-12-06T23:40:00+08:00', stream: 'audit' }
  assert.equal(describeLogEntry({ ...base, action: 'reply_skipped_natural_end', detail: { reason: 'goodnight', decided_by: 'model' } }).message,
    '她觉得这段聊天自然结束了（互道了晚安），这条没有回')
  assert.equal(describeLogEntry({ ...base, action: 'reply_closure_linger', detail: { reason: 'sleep' } }).message, '她简短收了个尾（对方说去睡了）')
  assert.equal(describeLogEntry({ ...base, action: 'reply_closure_overridden', detail: { from: 'close', to: 'continue', guard: 'G3' } }).message,
    '她想收尾，但对方分享了新东西，照常回复了')
  assert.equal(describeLogEntry({ ...base, action: 'reply_closure_linger', detail: {} }).message, '她简短收了个尾')
})


test('D30：角色包上限 450 MB；下载拿得到响应头，用来读跳过的表情张数', async () => {
  const env = createEnv(() => successEnvelope({}))
  const { ROLE_PACKAGE_MAX_BYTES } = env.load('api/roles.ts')
  assert.equal(ROLE_PACKAGE_MAX_BYTES, 450 * 1024 * 1024)
  const { fetchBlob } = env.load('utils/blob.ts')
  const seen = []
  const fetched = await fetchBlob('/api/v1/roles/a/export?include_stickers=true', {
    fetchImpl: async url => {
      seen.push(url)
      return new Response('zip', { headers: { 'Content-Disposition': 'attachment; filename="role-a.sor"', 'X-Stella-Stickers-Skipped': '2' } })
    }
  })
  assert.deepEqual(seen, ['/api/v1/roles/a/export?include_stickers=true'])
  assert.equal(fetched.filename, 'role-a.sor')
  assert.equal(fetched.headers.get('x-stella-stickers-skipped'), '2')
})
