/**
 * G27 / K29 桌面通知：只在「没暂停 → 暂停」时发一条，文案不含联系人和正文。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/utils/sendPauseNotice.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
const module = { exports: {} }
vm.runInNewContext(outputText, { module, exports: module.exports }, { filename: 'sendPauseNotice.ts' })
const notice = module.exports

test('只在没暂停变成暂停时通知；刚启动就在暂停也通知一次；一直暂停不重复', () => {
  assert.equal(notice.shouldNotifySendPause(null, true), true)
  assert.equal(notice.shouldNotifySendPause(false, true), true)
  assert.equal(notice.shouldNotifySendPause(true, true), false)
  assert.equal(notice.shouldNotifySendPause(true, false), false)
  assert.equal(notice.shouldNotifySendPause(null, false), false)
})

test('通知文案是固定的，提到「我已核对，继续发送」', () => {
  assert.match(notice.SEND_PAUSE_NOTICE.body, /我已核对，继续发送/)
  assert.ok(notice.SEND_PAUSE_NOTICE.title.length <= 20)
})
