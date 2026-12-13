/**
 * B4 记忆星图 fixture 端到端契约守卫（Phase 2C 规格 §6）
 *
 * api-contract.test.mjs 只验前端 api/constellation.ts 的请求与解包；
 * 这里真起 fixture 服务，验它返回的 payload 本身满足契约：字段结构、数值范围、
 * 三层球壳半径、边端点闭合、include_dormant / limit 的过滤语义与错误码。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))
const ROLE = 'default'

/** 契约 §4.1 的三层球壳半径区间，视觉分层直接依赖它 */
const SHELL_RANGE = {
  star: [0.2, 0.55],
  planet: [0.55, 0.78],
  dust: [0.78, 1.0]
}
const EDGE_KINDS = new Set(['consolidation', 'promotion', 'extraction'])
const DRILLDOWNS = new Set(['evidence', 'trace', 'none'])
const RETENTIONS = new Set(['short', 'mid', 'long'])

async function startFixture(t) {
  const child = spawn(process.execPath, [fixturePath], {
    env: { ...process.env, FIXTURE_PORT: '0' },
    stdio: ['ignore', 'pipe', 'pipe']
  })
  let stdout = ''
  let stderr = ''
  child.stdout.setEncoding('utf8')
  child.stderr.setEncoding('utf8')
  child.stdout.on('data', chunk => { stdout += chunk })
  child.stderr.on('data', chunk => { stderr += chunk })

  t.after(async () => {
    if (child.exitCode !== null || child.signalCode !== null) return
    const exited = once(child, 'exit')
    child.kill()
    await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 1000))])
  })

  const startup = new Promise((resolve, reject) => {
    child.stdout.on('data', () => {
      const match = stdout.match(/synthetic API on http:\/\/127\.0\.0\.1:(\d+)/)
      if (match) resolve(Number(match[1]))
    })
    child.once('error', reject)
    child.once('exit', code => reject(new Error(`fixture exited before startup (${code}): ${stderr}`)))
  })
  let timer
  const port = await Promise.race([
    startup,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`fixture startup timed out: ${stderr}`)), 5000)
    })
  ])
  clearTimeout(timer)
  return `http://127.0.0.1:${port}`
}

/** D24：前端不再传 scope_id；只有测「未知 scope」时才带 */
function constellationUrl(baseUrl, { scope = null, limit = 300, includeDormant = false } = {}) {
  const scopeParam = scope === null ? '' : `&scope_id=${scope}`
  return `${baseUrl}/v1/memory/constellation?role_id=${ROLE}${scopeParam}&limit=${limit}&include_dormant=${includeDormant}`
}

test('星图 fixture 的 payload 满足 B4 契约：字段、数值域、球壳分层与边闭合', async t => {
  const baseUrl = await startFixture(t)

  const response = await fetch(constellationUrl(baseUrl, { includeDormant: true }))
  assert.equal(response.status, 200)
  const body = await response.json()
  assert.equal(body.success, true)
  const data = body.data

  // 坐标是 stable_hash_v1 的稳定散布，不是语义聚类——这条翻了前端的免责文案就白写了
  assert.deepEqual(data.layout, { version: 'stable_hash_v1', semantic_proximity: false })

  assert.ok(data.nodes.length > 0, '必须返回节点，否则验不出渲染')
  assert.equal(typeof data.total_estimate, 'number')
  assert.equal(typeof data.truncated, 'boolean')
  assert.equal(typeof data.edge_total_estimate, 'number')
  assert.equal(typeof data.edges_truncated, 'boolean')

  const kinds = new Set(data.nodes.map(node => node.visual_kind))
  assert.deepEqual([...kinds].sort(), ['dust', 'planet', 'star'], '三类视觉节点必须齐备')

  for (const node of data.nodes) {
    const where = `node ${node.id}`
    assert.equal(typeof node.id, 'string', where)
    assert.equal(typeof node.label, 'string', where)
    assert.ok(DRILLDOWNS.has(node.drilldown), `${where} drilldown=${node.drilldown}`)
    assert.ok(RETENTIONS.has(node.retention), `${where} retention=${node.retention}`)
    assert.equal(typeof node.dormant, 'boolean', where)
    assert.ok(Array.isArray(node.entity_ids), where)
    assert.ok(!Number.isNaN(Date.parse(node.occurred_at)), `${where} occurred_at=${node.occurred_at}`)

    for (const key of ['glow_weight', 'importance', 'confidence']) {
      const value = node[key]
      assert.equal(typeof value, 'number', `${where} ${key} 必须是数字`)
      assert.ok(value >= 0 && value <= 1, `${where} ${key}=${value} 越界`)
    }
    assert.ok(
      node.retention_score === null || (node.retention_score >= 0 && node.retention_score <= 1),
      `${where} retention_score=${node.retention_score} 越界`
    )

    for (const axis of ['x', 'y', 'z']) {
      const value = node[axis]
      assert.equal(typeof value, 'number', `${where} ${axis} 不能是 null/NaN`)
      assert.ok(Number.isFinite(value), `${where} ${axis}=${value}`)
      assert.ok(value >= -1 && value <= 1, `${where} ${axis}=${value} 超出归一化范围`)
    }

    // 三层球壳：半径落错区间，前端的分层视觉就失真
    const [min, max] = SHELL_RANGE[node.visual_kind]
    const radius = Math.hypot(node.x, node.y, node.z)
    assert.ok(
      radius >= min - 1e-6 && radius <= max + 1e-6,
      `${where} (${node.visual_kind}) 半径 ${radius.toFixed(4)} 不在 [${min}, ${max}]`
    )
  }

  // 边端点必须都在节点集合里，否则前端会连到不存在的坐标
  const nodeIds = new Set(data.nodes.map(node => node.id))
  assert.ok(data.edges.length > 0, '必须返回边')
  for (const edge of data.edges) {
    assert.equal(typeof edge.id, 'string')
    assert.ok(EDGE_KINDS.has(edge.kind), `edge ${edge.id} kind=${edge.kind}`)
    assert.ok(nodeIds.has(edge.source), `edge ${edge.id} source ${edge.source} 不在节点集合`)
    assert.ok(nodeIds.has(edge.target), `edge ${edge.id} target ${edge.target} 不在节点集合`)
  }
  assert.deepEqual(
    [...new Set(data.edges.map(edge => edge.kind))].sort(),
    ['consolidation', 'extraction', 'promotion'],
    '三类来源边必须齐备'
  )
})

test('星图 fixture 的 include_dormant 与 limit 真实生效', async t => {
  const baseUrl = await startFixture(t)

  const withDormant = (await (await fetch(constellationUrl(baseUrl, { includeDormant: true }))).json()).data
  const withoutDormant = (await (await fetch(constellationUrl(baseUrl, { includeDormant: false }))).json()).data

  assert.ok(withDormant.nodes.some(node => node.dormant), '必须有休眠节点，否则开关验不出效果')
  assert.ok(withoutDormant.nodes.every(node => !node.dormant), 'include_dormant=false 时不得返回休眠节点')
  assert.ok(withoutDormant.nodes.length < withDormant.nodes.length)

  const limited = (await (await fetch(constellationUrl(baseUrl, { limit: 3, includeDormant: true }))).json()).data
  assert.equal(limited.nodes.length, 3)
  assert.equal(limited.truncated, true)
  assert.equal(limited.total_estimate, withDormant.nodes.length)

  // 截断后仍不能出现悬空边
  const limitedIds = new Set(limited.nodes.map(node => node.id))
  for (const edge of limited.edges) {
    assert.ok(limitedIds.has(edge.source) && limitedIds.has(edge.target), `截断后 edge ${edge.id} 悬空`)
  }
})

test('星图 fixture 对未知 scope 返回 422 ROLE_SCOPE_UNBOUND 且不吐数据（D24 §7.2）', async t => {
  const baseUrl = await startFixture(t)

  const response = await fetch(constellationUrl(baseUrl, { scope: 'not-a-known-scope' }))
  assert.equal(response.status, 422)
  const body = await response.json()
  assert.equal(body.success, false)
  assert.equal(body.error.code, 'ROLE_SCOPE_UNBOUND')
  assert.equal(body.data, undefined)
})
