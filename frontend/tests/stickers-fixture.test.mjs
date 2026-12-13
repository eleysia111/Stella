/**
 * 表情库 fixture（v1.1.3 G17）按 docs/N11-STICKER-LIBRARY-CONTRACT.md 返回：按角色隔离、按文件头识别、
 * md5 去重、只能收藏的原因、超过 50 个整批拒绝、同角色一次一个任务、PATCH 校验、能力开关。
 * 前端页面只认这些形状，fixture 跑偏会让页面在假数据上「看起来对」。
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))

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
  let timer
  const port = await Promise.race([
    new Promise((resolve, reject) => {
      child.stdout.on('data', () => {
        const match = stdout.match(/synthetic API on http:\/\/127\.0\.0\.1:(\d+)/)
        if (match) resolve(Number(match[1]))
      })
      child.once('exit', code => reject(new Error(`fixture exited before startup (${code}): ${stderr}`)))
    }),
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`fixture startup timed out: ${stderr}`)), 5000) })
  ])
  clearTimeout(timer)
  const origin = `http://127.0.0.1:${port}`
  return async (path, method = 'GET', body) => {
    const isForm = body instanceof FormData
    const response = await fetch(`${origin}${path}`, {
      method,
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
      headers: body === undefined || isForm ? undefined : { 'Content-Type': 'application/json' }
    })
    const type = response.headers.get('content-type') || ''
    return { status: response.status, type, body: type.includes('json') ? await response.json() : await response.text() }
  }
}

const GIF_2 = Buffer.concat([Buffer.from('GIF89a'), Buffer.from([0x21, 0xf9, 0x04, 0, 0, 0, 0, 0, 0x21, 0xf9, 0x04, 0, 0, 0, 0, 0])])
const PNG = Buffer.concat([Buffer.from([0x89]), Buffer.from('PNG\r\n\x1a\n'), Buffer.from('IHDR-static')])
const APNG = Buffer.concat([Buffer.from([0x89]), Buffer.from('PNG\r\n\x1a\n'), Buffer.from('acTL-anim')])
const WEBP_ANIM = Buffer.concat([Buffer.from('RIFF'), Buffer.from([0, 0, 0, 0]), Buffer.from('WEBPVP8X'), Buffer.from('ANIM')])

function form(files, autoTag) {
  const data = new FormData()
  for (const [name, bytes] of files) data.append('files', new Blob([bytes]), name)
  if (autoTag !== undefined) data.append('auto_tag', String(autoTag))
  return data
}

async function runJob(call, roleId, jobId) {
  for (let i = 0; i < 40; i++) {
    const { body } = await call(`/v1/roles/${roleId}/stickers/import/${jobId}`)
    if (body.data.status !== 'running') return body.data
  }
  throw new Error('import job never finished')
}

test('N11：列表按角色隔离，带 counts、能力字段和导入偏好；筛选与排序由服务端做', async t => {
  const call = await startFixture(t)
  const own = (await call('/v1/roles/default/stickers')).body.data
  assert.equal(own.counts.total, 8)
  assert.deepEqual(Object.keys(own.counts).sort(), ['collect_only', 'image', 'image_disabled', 'sticker', 'total', 'total_bytes', 'untagged'])
  // D30 §2：导出对话框的「约 X MB」
  assert.equal(own.counts.total_bytes, own.items.reduce((sum, item) => sum + item.bytes, 0))
  assert.equal(own.send_capability.status, 'unverified')
  assert.equal(own.tagging_capability.image_input, 'supported')
  assert.equal(own.import_preferences.auto_tag, true)
  assert.ok(own.items.every(item => !('md5' in item) && !('preview' in item)))
  // 默认最近导入在前
  const imported = own.items.map(item => item.imported_at)
  assert.deepEqual(imported, [...imported].sort().reverse())
  // 「最近发过」：发过的按时间在前，没发过的在后
  const sent = (await call('/v1/roles/default/stickers?sort=last_sent')).body.data.items
  assert.deepEqual(sent.slice(0, 3).map(item => item.name), ['白羽 · 害羞', '早上好呀', '晚安晚安'])
  assert.equal((await call('/v1/roles/default/stickers?send_mode=untagged')).body.data.items.length, 1)
  assert.equal((await call('/v1/roles/default/stickers?emotion=sleepy')).body.data.items[0].name, '晚安晚安')
  assert.equal((await call('/v1/roles/default/stickers?enabled=false')).body.data.items[0].name, '生气了')
  assert.equal((await call('/v1/roles/default/stickers?emotion=bogus')).status, 422)

  // 不共用：别的角色看不到，用另一个角色的 role_id 访问这张也是 404
  const other = (await call('/v1/roles/stella/stickers')).body.data
  assert.equal(other.counts.total, 0)
  const slug = own.items[0].slug
  assert.equal((await call(`/v1/roles/stella/stickers/${slug}/file`)).status, 404)
  assert.equal((await call(`/v1/roles/stella/stickers/${slug}`, 'PATCH', { name: 'x' })).status, 404)
  assert.equal((await call('/v1/roles/nobody/stickers')).status, 404)
  const file = await call(`/v1/roles/default/stickers/${slug}/file`)
  assert.equal(file.status, 200)
})

test('N11：导入按文件头识别、去重、只能收藏、拒收；超过 50 个整批 422；同角色一次一个任务', async t => {
  const call = await startFixture(t)
  const tooMany = await call('/v1/roles/stella/stickers/import', 'POST', form(Array.from({ length: 51 }, (_, i) => [`${i}.gif`, GIF_2])))
  assert.equal(tooMany.status, 422)
  assert.equal(tooMany.body.error.code, 'STICKER_IMPORT_TOO_MANY')
  assert.equal(tooMany.body.error.details.count, 51)

  const files = [['早上好.gif', GIF_2], ['开心.gif', GIF_2], ['静态.png', PNG], ['动图.png', APNG], ['愣住.webp', WEBP_ANIM],
    ['报告.png', Buffer.from('not an image')], ['空.gif', Buffer.alloc(0)], ['伪装.gif', PNG]]
  const started = await call('/v1/roles/stella/stickers/import', 'POST', form(files, true))
  assert.equal(started.status, 202)
  assert.equal(started.body.data.total, files.length)
  const busy = await call('/v1/roles/stella/stickers/import', 'POST', form([['x.gif', GIF_2]]))
  assert.equal(busy.status, 409)
  assert.equal(busy.body.error.code, 'STICKER_IMPORT_IN_PROGRESS')

  const job = await runJob(call, 'stella', started.body.data.job_id)
  const by = Object.fromEntries(job.items.map(item => [item.filename, item]))
  assert.equal(by['早上好.gif'].status, 'imported')
  assert.equal(by['早上好.gif'].send_mode, 'sticker')
  assert.equal(by['早上好.gif'].tagging, 'done')
  assert.equal(by['开心.gif'].status, 'duplicate', '同一份字节按 md5 去重')
  assert.equal(by['开心.gif'].slug, by['早上好.gif'].slug)
  assert.equal(by['静态.png'].send_mode, 'image')
  assert.equal(by['动图.png'].collect_reason, 'animated_png')
  assert.equal(by['愣住.webp'].collect_reason, 'animated_webp')
  assert.equal(by['报告.png'].reason_code, 'STICKER_FORMAT_UNSUPPORTED')
  assert.equal(by['空.gif'].reason_code, 'STICKER_EMPTY')
  assert.equal(by['伪装.gif'].status, 'duplicate', '扩展名是 .gif 但文件头是 PNG：按内容识别，和静态.png 同一份')
  const library = (await call('/v1/roles/stella/stickers')).body.data
  assert.equal(library.counts.total, 4)
  const tagged = library.items.find(item => item.slug === by['早上好.gif'].slug)
  assert.deepEqual(tagged.scenes, ['good_morning'])
})

test('N11：关掉自动打标签或供应商不能看图时进「待打标签」；导入偏好记住上一次', async t => {
  const call = await startFixture(t)
  const first = await call('/v1/roles/stella/stickers/import', 'POST', form([['a.gif', GIF_2]], false))
  const job = await runJob(call, 'stella', first.body.data.job_id)
  assert.equal(job.items[0].send_mode, 'untagged')
  assert.equal(job.items[0].tagging, 'skipped')
  assert.equal((await call('/v1/roles/stella/stickers')).body.data.import_preferences.auto_tag, false)

  await call('/__fixture__/stickers?tagging=unsupported&send=no_channel')
  const second = await call('/v1/roles/stella/stickers/import', 'POST', form([['b.png', PNG]]))
  const job2 = await runJob(call, 'stella', second.body.data.job_id)
  assert.equal(job2.items[0].tagging, 'skipped', '省略 auto_tag 时沿用上一次（关）')
  const view = (await call('/v1/roles/stella/stickers')).body.data
  assert.equal(view.send_capability.status, 'no_channel')
  const slug = view.items[0].slug
  assert.equal((await call(`/v1/roles/stella/stickers/${slug}/retag`, 'POST')).body.error.code, 'STICKER_TAGGING_UNAVAILABLE')
  await call('/__fixture__/stickers?tagging=none')
  assert.equal((await call(`/v1/roles/stella/stickers/${slug}/retag`, 'POST')).status, 503)
})

test('N11：PATCH 校验词表和长度，动图不能设 allow_image_send；DELETE 后 404；retag 只给建议', async t => {
  const call = await startFixture(t)
  const items = (await call('/v1/roles/default/stickers')).body.data.items
  const gif = items.find(item => item.animated && item.send_mode === 'sticker')
  const png = items.find(item => !item.animated && item.send_mode === 'image')
  assert.equal((await call(`/v1/roles/default/stickers/${gif.slug}`, 'PATCH', { allow_image_send: false })).status, 422)
  assert.equal((await call(`/v1/roles/default/stickers/${gif.slug}`, 'PATCH', { emotions: ['happy', 'sad', 'shy', 'love'] })).status, 422)
  assert.equal((await call(`/v1/roles/default/stickers/${gif.slug}`, 'PATCH', { scenes: ['daily'] })).status, 422)
  assert.equal((await call(`/v1/roles/default/stickers/${gif.slug}`, 'PATCH', { tags: ['这是一个超过十二个字的很长很长的标签'] })).status, 422)
  const off = await call(`/v1/roles/default/stickers/${png.slug}`, 'PATCH', { allow_image_send: false })
  assert.equal(off.body.data.send_mode, 'image_disabled')
  const blocked = await call(`/v1/roles/default/stickers/${png.slug}`, 'PATCH', { tags: ['暴力'] })
  assert.equal(blocked.body.data.blocked_by_policy, true)
  const cleared = await call(`/v1/roles/default/stickers/${png.slug}`, 'PATCH', { emotions: [], scenes: [] })
  assert.equal(cleared.body.data.send_mode, 'untagged')

  const suggestion = await call(`/v1/roles/default/stickers/${gif.slug}/retag`, 'POST')
  assert.equal(suggestion.body.data.saved, false)
  assert.ok(Array.isArray(suggestion.body.data.suggestion.emotions))

  assert.equal((await call(`/v1/roles/default/stickers/${gif.slug}`, 'DELETE')).status, 200)
  assert.equal((await call(`/v1/roles/default/stickers/${gif.slug}/file`)).status, 404)
})

test('N11：停止导入时已出结果的保留，没开始的标 cancelled', async t => {
  const call = await startFixture(t)
  const files = Array.from({ length: 6 }, (_, i) => [`${i}.gif`, Buffer.concat([GIF_2, Buffer.from([i])])])
  const started = await call('/v1/roles/stella/stickers/import', 'POST', form(files))
  const id = started.body.data.job_id
  await call(`/v1/roles/stella/stickers/import/${id}`)
  const cancelled = (await call(`/v1/roles/stella/stickers/import/${id}/cancel`, 'POST')).body.data
  assert.equal(cancelled.status, 'cancelled')
  assert.ok(cancelled.items.some(item => item.status === 'imported'))
  assert.ok(cancelled.items.some(item => item.status === 'cancelled'))
  assert.equal((await call('/v1/roles/stella/stickers/import/nope')).status, 404)
})

test('V1.2 K46：批量删除 1–200 张，返回 deleted / missing；超出或空整批 422', async t => {
  const call = await startFixture(t)
  const before = (await call('/v1/roles/default/stickers')).body.data.items
  const slugs = before.slice(0, 2).map(item => item.slug)
  const result = await call('/v1/roles/default/stickers/batch-delete', 'POST', { slugs: [...slugs, 's-000000000000'] })
  assert.equal(result.status, 200)
  assert.deepEqual(result.body.data.deleted, slugs)
  assert.deepEqual(result.body.data.missing, ['s-000000000000'])
  assert.equal((await call('/v1/roles/default/stickers')).body.data.counts.total, before.length - 2)
  assert.equal((await call('/v1/roles/default/stickers/batch-delete', 'POST', { slugs: [] })).status, 422)
  assert.equal((await call('/v1/roles/default/stickers/batch-delete', 'POST', { slugs: Array.from({ length: 201 }, (_, i) => `s-${i}`) })).status, 422)
})

test('V1.2 K46：一键打标签逐张推进、结果直接保存、可以取消；与导入互斥；不能看图整批 409', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/stickers?untagged=6')
  const untagged = (await call('/v1/roles/default/stickers')).body.data.counts.untagged
  assert.equal(untagged, 7, '样例里原本 1 张待打标签，再加 6 张')

  const started = await call('/v1/roles/default/stickers/batch-retag', 'POST', { untagged: true })
  assert.equal(started.status, 202)
  assert.equal(started.body.data.total, 7)
  const jobId = started.body.data.job_id
  const busy = await call('/v1/roles/default/stickers/import', 'POST', form([['x.gif', GIF_2]]))
  assert.equal(busy.body.error.code, 'STICKER_JOB_BUSY')
  assert.equal((await call('/v1/roles/default/stickers/batch-retag', 'POST', { untagged: true })).body.error.code, 'STICKER_JOB_BUSY')

  let job
  for (let i = 0; i < 10; i++) {
    job = (await call(`/v1/roles/default/stickers/batch-retag/${jobId}`)).body.data
    if (job.status !== 'running') break
  }
  assert.equal(job.status, 'done')
  assert.equal(job.done, 7)
  assert.equal(job.failed, 2, '「待整理 4 超时」超时、「待整理 6 失败」失败')
  assert.deepEqual(job.items.filter(item => item.tagging !== 'done').map(item => item.tagging).sort(), ['failed', 'timeout'])
  const after = (await call('/v1/roles/default/stickers')).body.data
  assert.equal(after.counts.untagged, 2, '结果直接保存，只剩失败的两张')

  const again = await call('/v1/roles/default/stickers/batch-retag', 'POST', { slugs: after.items.slice(0, 5).map(item => item.slug) })
  const cancelled = (await call(`/v1/roles/default/stickers/batch-retag/${again.body.data.job_id}/cancel`, 'POST')).body.data
  assert.equal(cancelled.status, 'cancelled')
  assert.ok(cancelled.items.every(item => item.tagging === 'cancelled'), '未开始的标 cancelled')
  assert.equal((await call('/v1/roles/default/stickers/batch-retag/nope')).status, 404)

  await call('/__fixture__/stickers?tagging=unsupported')
  assert.equal((await call('/v1/roles/default/stickers/batch-retag', 'POST', { untagged: true })).body.error.code, 'STICKER_TAGGING_UNAVAILABLE')
})
