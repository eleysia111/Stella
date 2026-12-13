/**
 * G32：fixture 按 D25 给出身份块、「出现过的群」、记忆 entities、信念 subject 和头像接口。
 * 前端按这份 fixture 开发，K38 交付后以真实后端复核。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))
const SOURCES = new Set(['address_book', 'channel_remark', 'channel_nickname', 'channel_group_nickname', 'masked_id'])

async function startFixture(t) {
  const child = spawn(process.execPath, [fixturePath], { env: { ...process.env, FIXTURE_PORT: '0' }, stdio: ['ignore', 'pipe', 'pipe'] })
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
  const port = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`fixture startup timed out: ${stderr}`)), 5000)
    child.stdout.on('data', () => {
      const match = stdout.match(/synthetic API on http:\/\/127\.0\.0\.1:(\d+)/)
      if (match) { clearTimeout(timer); resolve(Number(match[1])) }
    })
    child.once('exit', code => { clearTimeout(timer); reject(new Error(`fixture exited (${code}): ${stderr}`)) })
  })
  return `http://127.0.0.1:${port}`
}

const getData = async url => {
  const response = await fetch(url)
  assert.equal(response.status, 200, url)
  return (await response.json()).data
}

function assertIdentity(item, where) {
  assert.equal(typeof item.entity_id, 'string', where)
  assert.ok(typeof item.display_name === 'string' && item.display_name.trim(), `${where}: display_name 永远非空`)
  assert.ok(!item.display_name.startsWith('wxid_'), `${where}: 名字不能是 wxid`)
  assert.ok(SOURCES.has(item.display_name_source), `${where}: ${item.display_name_source}`)
  assert.ok(item.kind === 'person' || item.kind === 'group', where)
  assert.ok(item.avatar === null || typeof item.avatar.url === 'string', where)
}

test('关系列表：每行都有身份块，覆盖五种样例，群以 kind: group 列出', async t => {
  const base = await startFixture(t)
  const data = await getData(`${base}/v1/contacts/list?role_id=shiroha&limit=500`)
  data.contacts.forEach(row => {
    assertIdentity(row, row.entity_id)
    assert.equal(typeof row.in_address_book, 'boolean')
  })
  const sources = new Set(data.contacts.map(row => row.display_name_source))
  for (const source of SOURCES) assert.ok(sources.has(source), `缺少 ${source} 样例`)
  assert.ok(data.contacts.some(row => row.kind === 'group' && row.avatar), '有头像的群')
  assert.ok(data.contacts.some(row => row.avatar) && data.contacts.some(row => !row.avatar && row.kind === 'person'))
  const masked = data.contacts.find(row => row.display_name_source === 'masked_id')
  assert.match(masked.display_name, /^微信用户 ··.{4}$/)
})

test('关系详情：人带「出现过的群」（倒序），群不带', async t => {
  const base = await startFixture(t)
  const person = await getData(`${base}/v1/contacts/wxid_chat_only_linxiao/relationship?role_id=shiroha`)
  assertIdentity(person, 'person')
  assert.equal(person.groups.length, 2)
  assert.ok(person.groups[0].last_seen_at > person.groups[1].last_seen_at)
  person.groups.forEach(group => assert.ok(group.display_name && group.entity_id.endsWith('@chatroom')))
  const privateOnly = await getData(`${base}/v1/contacts/wxid_chat_only_mama/relationship?role_id=shiroha`)
  assert.deepEqual(privateOnly.groups, [])
  // D26 §8：收尾记录（closed / linger / 没有）；群不带
  assert.equal(person.closure.state, 'closed')
  assert.ok(person.closure.summary && person.closure.proactive_hold_until)
  assert.equal(privateOnly.closure.state, 'linger')
  assert.equal((await getData(`${base}/v1/contacts/wxid_chat_only_ayu/relationship?role_id=shiroha`)).closure, null)
  const group = await getData(`${base}/v1/contacts/${encodeURIComponent('fixture_badminton@chatroom')}/relationship?role_id=shiroha`)
  assert.equal(group.kind, 'group')
  assert.equal('groups' in group, false)
  assert.equal('closure' in group, false)
})

test('情景带与 entity_ids 同序同长的 entities；信念带 subject', async t => {
  const base = await startFixture(t)
  const episodes = await getData(`${base}/v1/memory/episodes?role_id=shiroha&limit=20`)
  const withPeople = episodes.items.filter(item => item.entity_ids.length)
  assert.ok(withPeople.length)
  withPeople.forEach(item => {
    assert.deepEqual(item.entities.map(entity => entity.entity_id), item.entity_ids)
    item.entities.forEach(entity => assertIdentity(entity, item.id))
  })
  const beliefs = await getData(`${base}/v1/beliefs?role_id=shiroha&page=1&pageSize=20`)
  beliefs.items.forEach(item => {
    assert.equal(item.subject.entity_id, item.subject_entity_id)
    assertIdentity(item.subject, item.subject_entity_id)
  })
  // 不在名录里的主体按脱敏 ID
  assert.equal(beliefs.items.find(item => item.subject_entity_id === 'wxid_bob').subject.display_name_source, 'masked_id')
})

test('头像接口：有头像 200 + ETag，If-None-Match 304，没有头像 404 CONTACT_AVATAR_NOT_FOUND', async t => {
  const base = await startFixture(t)
  const list = await getData(`${base}/v1/contacts/list?role_id=shiroha&limit=500`)
  const withAvatar = list.contacts.find(row => row.avatar)
  const url = `${base}${withAvatar.avatar.url.replace(/^\/api/, '')}`
  const ok = await fetch(url)
  assert.equal(ok.status, 200)
  assert.equal(ok.headers.get('content-type'), 'image/png')
  assert.equal(ok.headers.get('cache-control'), 'private, no-cache')
  const etag = ok.headers.get('etag')
  assert.ok(etag)
  assert.equal((await fetch(url, { headers: { 'If-None-Match': etag } })).status, 304)
  const missing = await fetch(`${base}/v1/contacts/wxid_chat_only_mama/avatar?role_id=shiroha`)
  assert.equal(missing.status, 404)
  assert.equal((await missing.json()).error.code, 'CONTACT_AVATAR_NOT_FOUND')
})

test('G34 / K44：情景带 narrative_status，回填进度按状态计数；全部整理完时 pending、running 归零', async t => {
  const base = await startFixture(t)
  const page = await getData(`${base}/v1/memory/episodes?role_id=shiroha&limit=20`)
  for (const item of page.items) {
    assert.ok(['pending', 'running', 'generated', 'failed'].includes(item.narrative_status), item.id)
    assert.equal(item.narrative_status === 'generated', Boolean(item.narrative), item.id)
  }
  let status = await getData(`${base}/v1/memory/episodes/narrative-status?role_id=shiroha`)
  // K47 加 rate_per_hour；paused 是 G36 的目标契约字段（K47 尚未提供）
  assert.deepEqual(Object.keys(status).sort(), ['failed', 'generated', 'paused', 'pending', 'rate_per_hour', 'running'])
  assert.equal(status.paused, null)
  // pending 含 running
  assert.ok(status.pending > 0 && status.running > 0 && status.running <= status.pending && status.failed > 0)
  assert.equal(status.pending + status.generated + status.failed, 45)
  await getData(`${base}/__fixture__/narrative?done=1`)
  status = await getData(`${base}/v1/memory/episodes/narrative-status?role_id=shiroha`)
  assert.equal(status.pending, 0)
  assert.equal(status.running, 0)
  await getData(`${base}/__fixture__/narrative?done=0&rate=0&paused=403`)
  status = await getData(`${base}/v1/memory/episodes/narrative-status?role_id=shiroha`)
  assert.equal(status.rate_per_hour, 0)
  assert.equal(status.paused.reason, 'llm_http_403')
  assert.match(status.paused.retry_at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/)
})
