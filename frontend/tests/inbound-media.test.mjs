/**
 * G26（v1.1.5 G22 遗留）：收到的表情、图片的占位与原因文案。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/utils/inboundMedia.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
const module = { exports: {} }
vm.runInNewContext(outputText, { module, exports: module.exports }, { filename: 'inboundMedia.ts' })
const media = module.exports

test('占位：读到的写「[表情]」，没读到的写「[表情，未能读取]」；模型看不了图也算没读到', () => {
  assert.equal(media.mediaPlaceholder({ kind: 'emoji', status: 'hydrated', reason: null }), '[表情]')
  assert.equal(media.mediaPlaceholder({ kind: 'emoji', status: 'unavailable', reason: 'download_failed' }), '[表情，未能读取]')
  assert.equal(media.mediaPlaceholder({ kind: 'image', status: 'unavailable', reason: 'key_missing' }), '[图片，未能读取]')
  assert.equal(media.mediaPlaceholder({ kind: 'animated_emoji', status: 'hydrated', reason: 'model_no_vision' }), '[动图，未能读取]')
  assert.equal(media.mediaSummary([{ kind: 'emoji', status: 'hydrated' }, { kind: 'image', status: 'unavailable', reason: 'cache_miss' }]), '[表情] [图片，未能读取]')
  assert.equal(media.mediaSummary(undefined), '')
})

test('原因：D17、K22a、K22 第 3 步的原因码都有中文，未登记的原样显示', () => {
  for (const code of ['key_missing', 'cache_miss', 'decode_failed', 'unsupported', 'download_failed', 'model_no_vision']) {
    assert.notEqual(media.mediaReasonText(code), code, code)
  }
  assert.equal(media.mediaReasonText('brand_new'), 'brand_new')
  assert.equal(media.mediaReasonText(null), '原因未知')
})
