/**
 * 画表情包 fixture（v1.1.4 G19b–G19d）按 docs/N12-STICKER-DRAWING-CONTRACT.md 返回：形象卡、AI 补全、画一张、
 * 伴侣现画设置与「不再选用」，全部按角色隔离。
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


const PNG = Buffer.concat([Buffer.from([0x89]), Buffer.from('PNG\r\n\x1a\n'), Buffer.from('IHDR-ref')])
const base = '/v1/roles/default'

function upload(bytes, name = 'ref.png') {
  const data = new FormData()
  data.append('file', new Blob([bytes]), name)
  return data
}

test('N12 §3：形象卡——参考图上限、从形象里挑、删除回到 draft/empty、AI 补全只在一张图时可用、确认后 ready', async t => {
  const call = await startFixture(t)
  const initial = (await call(`${base}/sticker-style`)).body.data
  assert.equal(initial.status, 'draft')
  assert.deepEqual(initial.references, [{ file: 'ref-1.png', source: 'user' }])
  assert.equal((await call(`${base}/sticker-style/references/ref-1.png`)).status, 200)

  // AI 补全：候选不保存，预览按 token 取，换角色取不到
  const completed = await call(`${base}/sticker-style/complete`, 'POST')
  assert.equal(completed.status, 200)
  const token = completed.body.data.turnaround_token
  assert.ok(completed.body.data.style_description && completed.body.data.appearance_points)
  assert.equal((await call(`${base}/sticker-style`)).body.data.status, 'draft')
  assert.equal((await call(`${base}/sticker-style/complete/${token}/image`)).status, 200)
  assert.equal((await call(`/v1/roles/stella/sticker-style/complete/${token}/image`)).status, 404)

  const confirmed = await call(`${base}/sticker-style`, 'PUT', { style_description: '日系 Q 版', appearance_points: '银白长发', turnaround_token: token })
  assert.equal(confirmed.body.data.status, 'ready')
  assert.deepEqual(confirmed.body.data.references.map(ref => ref.source), ['user', 'ai_turnaround'])
  assert.equal((await call(`${base}/sticker-style/complete`, 'POST')).status, 422, '两张参考图时不能 AI 补全')

  // 加参考图后要重新确认；最多 4 张；只收图片
  const added = await call(`${base}/sticker-style/references`, 'POST', upload(PNG))
  assert.equal(added.body.data.status, 'draft')
  assert.equal((await call(`${base}/sticker-style/references`, 'POST', { from_asset: 'illustration' })).status, 200)
  assert.equal((await call(`${base}/sticker-style/references`, 'POST', upload(PNG))).status, 422)
  assert.equal((await call(`${base}/sticker-style/references/ref-4.png`, 'DELETE')).status, 200)
  assert.equal((await call(`${base}/sticker-style/references`, 'POST', upload(Buffer.from('text'), 'a.png'))).status, 415)
  assert.equal((await call(`${base}/sticker-style`, 'PUT', { style_description: 'x'.repeat(301), appearance_points: '' })).status, 422)

  // 别的角色从空开始；删光参考图回到 empty
  assert.equal((await call('/v1/roles/stella/sticker-style')).body.data.status, 'empty')
  for (const file of ['ref-1.png', 'ref-2.png', 'ref-3.png']) await call(`${base}/sticker-style/references/${file}`, 'DELETE')
  assert.equal((await call(`${base}/sticker-style`)).body.data.status, 'empty')

  // 对话供应商不能看图时不能 AI 补全
  await call(`${base}/sticker-style/references`, 'POST', upload(PNG))
  await call('/__fixture__/stickers?tagging=unsupported')
  assert.equal((await call(`${base}/sticker-style/complete`, 'POST')).body.error.code, 'STICKER_TAGGING_UNAVAILABLE')
})

test('N12 §4：画一张——前提不满足按原因报错、词表与配字校验、预览入库为 ai_drawn、并发 409、审核拒绝 502', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/sticker-drawing?delay=50')
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'happy', scene: 'greeting' })).body.error.code, 'STICKER_STYLE_NOT_READY')
  await call('/__fixture__/sticker-drawing?style=default:ready&image=none')
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'happy', scene: 'greeting' })).body.error.code, 'NO_IMAGE_PROVIDER')
  await call('/__fixture__/sticker-drawing?image=edits_unsupported')
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'happy', scene: 'greeting' })).body.error.code, 'IMAGE_PROVIDER_EDITS_UNSUPPORTED')
  await call('/__fixture__/sticker-drawing?image=ready')

  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'daily', scene: 'greeting' })).status, 422)
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'happy', scene: 'greeting', caption: '一二三四五六七八九' })).status, 422)

  const drawn = (await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'shy', scene: 'praised', caption: '才、才没有呢' })).body.data
  assert.match(drawn.preview_url, /\/stickers\/draw\/[0-9a-f]+\/image$/)
  assert.equal((await call(`${base}/stickers/draw/${drawn.draw_token}/image`)).status, 200)
  assert.equal((await call(`/v1/roles/stella/stickers/draw/${drawn.draw_token}/save`, 'POST')).status, 404, '别的角色的 token 一律 404')
  const saved = (await call(`${base}/stickers/draw/${drawn.draw_token}/save`, 'POST')).body.data
  assert.equal(saved.source, 'ai_drawn')
  assert.equal(saved.trigger, 'manual')
  assert.equal(saved.send_mode, 'image')
  assert.equal(saved.name, '白羽 · 害羞 · 才、才没有呢')
  assert.deepEqual([saved.emotions, saved.scenes], [['shy'], ['praised']])
  assert.ok((await call(`${base}/stickers`)).body.data.items.some(item => item.slug === saved.slug))

  await call('/__fixture__/sticker-drawing?fault=IMAGE_GENERATION_REJECTED')
  const rejected = await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'happy', scene: 'greeting' })
  assert.equal(rejected.status, 502)
  assert.equal(rejected.body.error.code, 'IMAGE_GENERATION_REJECTED')

  await call('/__fixture__/sticker-drawing?delay=600')
  const first = call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'happy', scene: 'greeting' })
  await new Promise(resolve => setTimeout(resolve, 100))
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手打招呼', emotion: 'sad', scene: 'apology' })).body.error.code, 'STICKER_DRAW_BUSY')
  assert.equal((await first).status, 200)
})

test('D20 / D21：自由提示词必填 ≤ 500 字、标签可不填（入库自动识别，看不了图进待打标签）、背景没去掉要标出来；AI 润色不保存', async t => {
  const call = await startFixture(t)
  await call('/__fixture__/sticker-drawing?style=default:ready')
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '  ' })).status, 422)
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '字'.repeat(501) })).status, 422)
  assert.equal((await call(`${base}/stickers/draw`, 'POST', { prompt: '挥手', emotion: 'daily' })).status, 422)

  const free = (await call(`${base}/stickers/draw`, 'POST', { prompt: '拿着键盘喊 token 来' })).body.data
  assert.equal(free.background_removed, true)
  const tagged = (await call(`${base}/stickers/draw/${free.draw_token}/save`, 'POST')).body.data
  assert.deepEqual([tagged.emotions.length, tagged.scenes.length, tagged.send_mode], [1, 1, 'image'], 'Q14：自动识别出标签')

  await call('/__fixture__/stickers?tagging=unsupported')
  await call('/__fixture__/sticker-drawing?background=failed')
  const plain = (await call(`${base}/stickers/draw`, 'POST', { prompt: '抱着枕头发呆' })).body.data
  assert.equal(plain.background_removed, false)
  const untagged = (await call(`${base}/stickers/draw/${plain.draw_token}/save`, 'POST')).body.data
  assert.deepEqual([untagged.emotions, untagged.scenes, untagged.send_mode], [[], [], 'untagged'])

  const polished = await call(`${base}/stickers/prompt-polish`, 'POST', { prompt: '拿着键盘喊 token 来' })
  assert.equal(polished.status, 200)
  assert.ok([...polished.body.data.prompt].length <= 300)
  assert.equal((await call(`${base}/stickers/prompt-polish`, 'POST', { prompt: '' })).status, 200, '空的也能润色')
  await call('/__fixture__/sticker-drawing?polish=fail')
  assert.equal((await call(`${base}/stickers/prompt-polish`, 'POST', { prompt: 'x' })).body.error.code, 'UPSTREAM_TIMEOUT')
})

test('N12 §5：伴侣现画——默认关、上限 1–10、不可用时打不开；删掉 AI 画的记入「不再选用」，可以逐条解除；按 trigger 筛选', async t => {
  const call = await startFixture(t)
  const initial = (await call(`${base}/sticker-drawing`)).body.data
  assert.deepEqual(initial, { enabled: false, daily_limit: 3, drawn_today: 0, available: false, unavailable_reason: 'style_not_ready' })
  assert.equal((await call(`${base}/sticker-drawing`, 'PUT', { enabled: true, daily_limit: 3 })).status, 409)
  await call('/__fixture__/sticker-drawing?style=default:ready')
  assert.equal((await call(`${base}/sticker-drawing`, 'PUT', { enabled: true, daily_limit: 11 })).status, 422)
  const on = (await call(`${base}/sticker-drawing`, 'PUT', { enabled: true, daily_limit: 1 })).body.data
  assert.deepEqual([on.enabled, on.daily_limit, on.available, on.unavailable_reason], [true, 1, true, null])
  await call('/__fixture__/sticker-drawing?image=edits_unsupported')
  const off = (await call(`${base}/sticker-drawing`)).body.data
  assert.deepEqual([off.enabled, off.available, off.unavailable_reason], [false, false, 'edits_unsupported'])

  const companion = (await call(`${base}/stickers?trigger=companion`)).body.data.items
  assert.equal(companion.length, 1)
  assert.equal(companion[0].source, 'ai_drawn')
  assert.equal((await call(`${base}/sticker-drawing/blocked`)).body.data.items.length, 0)
  await call(`${base}/stickers/${companion[0].slug}`, 'DELETE')
  const blocked = (await call(`${base}/sticker-drawing/blocked`)).body.data.items
  assert.deepEqual(blocked.map(item => [item.emotion, item.scene]), [['shy', 'praised']])
  assert.equal((await call('/v1/roles/stella/sticker-drawing/blocked')).body.data.items.length, 0, '按角色隔离')
  assert.equal((await call(`${base}/sticker-drawing/blocked/shy/praised`, 'DELETE')).status, 200)
  assert.equal((await call(`${base}/sticker-drawing/blocked/shy/praised`, 'DELETE')).status, 404)
})
