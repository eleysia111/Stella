import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const fixturePath = fileURLToPath(new URL('./fixtures/memory-2.0-fixture-server.mjs', import.meta.url))
const fixtureToken = 'api-contract-fixture-token'
const scopeId = '22222222-2222-4222-8222-222222222222'
const baselineRoleId = '11111111-1111-4111-8111-111111111111'
const minimumRoleId = '33333333-3333-4333-8333-333333333333'
const highConfidenceRoleId = '44444444-4444-4444-8444-444444444444'
const lowConfidenceRoleId = '55555555-5555-4555-8555-555555555555'

test('companion status fixture exposes the documented HTTP contract and scenario matrix', async t => {
  const child = spawn(process.execPath, [fixturePath], {
    env: { ...process.env, FIXTURE_PORT: '0', FIXTURE_BEARER_TOKEN: fixtureToken },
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
  let startupTimer
  const port = await Promise.race([
    startup,
    new Promise((_, reject) => {
      startupTimer = setTimeout(() => reject(new Error(`fixture startup timed out: ${stderr}`)), 5000)
    })
  ])
  clearTimeout(startupTimer)

  const baseUrl = `http://127.0.0.1:${port}`
  const request = (path, authenticated = true) => fetch(`${baseUrl}${path}`, {
    headers: authenticated ? { Authorization: `Bearer ${fixtureToken}` } : {}
  })
  const read = async response => ({ status: response.status, body: await response.json() })

  const contexts = await read(await request('/v1/roles/contexts', false))
  assert.equal(contexts.status, 200)
  assert.ok(Array.isArray(contexts.body.data.items))
  assert.equal('contexts' in contexts.body.data, false)

  const bonding = await read(await request(`/v1/roles/${baselineRoleId}/scope/${scopeId}/companion-bonding`))
  assert.equal(bonding.status, 200)
  assert.equal(bonding.body.status, 'ok')
  assert.deepEqual(
    { role_id: bonding.body.data.role_id, scope_id: bonding.body.data.scope_id, entity_type: bonding.body.data.entity_type },
    { role_id: baselineRoleId, scope_id: scopeId, entity_type: 'companion' }
  )
  assert.equal(bonding.body.data.affection_level, 3)
  assert.equal(bonding.body.data.bond_tier, 'companion')
  assert.equal(bonding.body.data.affection_value, 75)
  assert.equal(bonding.body.data.bond_progress, 85)

  const emotion = await read(await request(`/v1/roles/${baselineRoleId}/scope/${scopeId}/companion-emotion?lang=en`))
  assert.equal(emotion.status, 200)
  assert.equal(emotion.body.status, 'ok')
  assert.equal(emotion.body.data.entity_type, 'companion')
  assert.equal(emotion.body.data.primary_emotion.dimension, 'joy')
  assert.equal(emotion.body.data.primary_emotion.label_en, 'Joy')
  assert.deepEqual(emotion.body.data.secondary_emotions.map(item => item.intensity), [58, 55])

  const minimum = await read(await request(`/v1/roles/${minimumRoleId}/scope/${scopeId}/companion-bonding`))
  assert.equal(minimum.status, 200)
  assert.equal(minimum.body.data.affection_level, 0)
  assert.equal(minimum.body.data.bond_tier, 'stranger')
  const minimumEmotion = await read(await request(`/v1/roles/${minimumRoleId}/scope/${scopeId}/companion-emotion`))
  assert.equal(minimumEmotion.status, 200)
  assert.equal(minimumEmotion.body.data.primary_emotion.confidence, 0.3)

  const high = await read(await request(`/v1/roles/${highConfidenceRoleId}/scope/${scopeId}/companion-emotion`))
  assert.equal(high.status, 200)
  assert.ok(high.body.data.primary_emotion.confidence >= 0.9)
  const low = await read(await request(`/v1/roles/${lowConfidenceRoleId}/scope/${scopeId}/companion-emotion`))
  assert.equal(low.status, 200)
  assert.ok(low.body.data.primary_emotion.confidence <= 0.6)

  const unauthorized = await read(await request(`/v1/roles/${baselineRoleId}/scope/${scopeId}/companion-bonding`, false))
  assert.equal(unauthorized.status, 401)
  assert.equal(unauthorized.body.code, 'UNAUTHORIZED')
  const wrongToken = await read(await fetch(`${baseUrl}/v1/roles/${baselineRoleId}/scope/${scopeId}/companion-bonding`, {
    headers: { Authorization: 'Bearer wrong-fixture-token' }
  }))
  assert.equal(wrongToken.status, 401)
  assert.equal(wrongToken.body.code, 'UNAUTHORIZED')
  const wrongMethod = await read(await fetch(`${baseUrl}/v1/roles/${baselineRoleId}/scope/${scopeId}/companion-bonding`, {
    method: 'POST', headers: { Authorization: `Bearer ${fixtureToken}` }
  }))
  assert.equal(wrongMethod.status, 405)
  assert.equal(wrongMethod.body.code, 'METHOD_NOT_ALLOWED')
  const malformed = await read(await request(`/v1/roles/not-a-uuid/scope/${scopeId}/companion-bonding`))
  assert.equal(malformed.status, 400)
  assert.equal(malformed.body.code, 'INVALID_CONTEXT_FORMAT')
  const malformedEncoding = await read(await request(`/v1/roles/%E0%A4%A/scope/${scopeId}/companion-bonding`))
  assert.equal(malformedEncoding.status, 400)
  assert.equal(malformedEncoding.body.code, 'INVALID_CONTEXT_FORMAT')
  const unknownRole = await read(await request('/v1/roles/99999999-9999-4999-8999-999999999999/scope/22222222-2222-4222-8222-222222222222/companion-emotion'))
  assert.equal(unknownRole.status, 404)
  assert.equal(unknownRole.body.code, 'CONTEXT_NOT_FOUND')
  const unknownScope = await read(await request(`/v1/roles/${baselineRoleId}/scope/77777777-7777-4777-8777-777777777777/companion-bonding`))
  assert.equal(unknownScope.status, 404)
  assert.equal(unknownScope.body.code, 'CONTEXT_NOT_FOUND')
  const unbound = await read(await request(`/v1/roles/${baselineRoleId}/scope/66666666-6666-4666-8666-666666666666/companion-bonding`))
  assert.equal(unbound.status, 422)
  assert.equal(unbound.body.code, 'CONTEXT_MISMATCH')
  const invalidLanguage = await read(await request(`/v1/roles/${baselineRoleId}/scope/${scopeId}/companion-emotion?lang=fr`))
  assert.equal(invalidLanguage.status, 400)
  assert.equal(invalidLanguage.body.code, 'INVALID_LANGUAGE')
})
