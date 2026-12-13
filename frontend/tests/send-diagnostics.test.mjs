/**
 * G28（v1.1.7 K30）：发送失败的子原因、超时停在哪一步、核对结果翻成中文；
 * 暂停原因「输入框里有不是她要发的文字」的提示与桌面通知。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

async function load(path) {
  const source = await readFile(new URL(`../src/${path}`, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
  const module = { exports: {} }
  vm.runInNewContext(outputText, { module, exports: module.exports }, { filename: path })
  return module.exports
}

const diag = await load('utils/sendDiagnostics.ts')
const notice = await load('utils/sendPauseNotice.ts')
const plain = value => JSON.parse(JSON.stringify(value))

test('paste_failed 写出哪项检查没通过，content_mismatch 带两位小数的相似度', () => {
  const detail = { reason: 'paste_failed', sub_reason: 'content_mismatch', similarity: 0.4213 }
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', detail),
    '粘贴后的检查没通过，没有按发送 · 输入框里的文字和要发的对不上（相似度 0.42）')
  assert.deepEqual(plain(diag.sendLogItems('wechat_send_unconfirmed', detail)), [
    { label: '停在', value: '粘贴后的检查没通过，没有按发送' },
    { label: '没通过的检查', value: '输入框里的文字和要发的对不上' },
    { label: '相似度', value: '0.42', mono: true }
  ])
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', { reason: 'paste_failed', sub_reason: 'chat_title_mismatch' }),
    '粘贴后的检查没通过，没有按发送 · 那一刻聊天窗口的标题对不上')
})

test('timeout 写出超时那一刻做到哪一步；旧后端没有子字段时只写步骤码', () => {
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', { reason: 'timeout', last_step: 'open_chat' }), '发送超时 · 停在「打开聊天窗口」')
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', { reason: 'busy' }), '排队等发送超时')
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', { reason: 'paste_failed', sub_reason: 'enter_unknown' }),
    '粘贴后的检查没通过，没有按发送 · 按回车时出错，可能已经发出')
  for (const step of ['prepare', 'activate', 'search', 'open_chat', 'paste', 'readback']) assert.match(diag.SEND_LAST_STEP_TEXT[step], /\p{Script=Han}/u)
})

test('核对结果与依据翻成中文；未登记的码原样显示，不猜', () => {
  assert.equal(diag.sendLogSummary('wechat_send_reconciled', { outcome: 'held', reason: 'foreign_input' }), '保持暂停 · 输入框里有不是她要发的文字，没有动它')
  assert.equal(diag.sendLogSummary('wechat_send_reconciled', { outcome: 'landed', reason: 'sent_from_input' }), '已发出 · 输入框里正是她要发的，补按了回车，已读回')
  assert.equal(diag.sendLogSummary('wechat_send_reconciled', { outcome: 'held', reason: 'enter_unconfirmed' }), '保持暂停 · 输入框里是她要发的，按了回车但没读回')
  assert.equal(diag.sendLogSummary('wechat_send_auto_resent', { outcome: 'not_sent' }), '重发也没发出，放进「需要处理的回复」')
  assert.equal(diag.sendLogSummary('wechat_send_reconciled', { outcome: 'not_sent', reason: 'brand_new' }), '未发出 · brand_new')
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', { reason: 'paste_failed', sub_reason: 'new_check' }), '粘贴后的检查没通过，没有按发送 · new_check')
})

test('K30 审计 wechat_send_reconciled 的详情：核对结果、依据、步骤码、子原因、相似度都翻出来', () => {
  const detail = { outcome: 'landed', reason: 'sent_from_input', step: 'paste_failed', sub_reason: 'content_mismatch', similarity: 0.93 }
  assert.deepEqual(plain(diag.sendLogItems('wechat_send_reconciled', detail)), [
    { label: '核对结果', value: '已发出' },
    { label: '依据', value: '输入框里正是她要发的，补按了回车，已读回' },
    { label: '停在', value: '粘贴后的检查没通过，没有按发送' },
    { label: '没通过的检查', value: '输入框里的文字和要发的对不上' },
    { label: '相似度', value: '0.93', mono: true }
  ])
})

test('相似度不是 0–1 的数不显示；不是发送事件或没有字段时不补', () => {
  assert.equal(diag.formatSimilarity(1.2), null)
  assert.equal(diag.formatSimilarity('0.5'), null)
  assert.equal(diag.formatSimilarity(0.9), '0.90')
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', {}), null)
  assert.equal(diag.sendLogSummary('stella_inbound_failed', { reason: 'timeout' }), null)
  assert.deepEqual(plain(diag.sendLogItems('stella_inbound_failed', { reason: 'timeout' })), [])
})

test('翻译里没有正文、联系人一类占位，只有固定文案', () => {
  const all = [diag.SEND_STEP_TEXT, diag.PASTE_CHECK_TEXT, diag.SEND_LAST_STEP_TEXT, diag.RECONCILE_OUTCOME_TEXT, diag.RECONCILE_REASON_TEXT]
  for (const map of all) for (const value of Object.values(map)) assert.doesNotMatch(value, /\$\{|\{\{/)
})

test('输入框里有别人的文字时，通知换成「请检查微信输入框」；文案固定，不带联系人和正文', () => {
  assert.equal(notice.sendPauseNotice('unconfirmed'), notice.SEND_PAUSE_NOTICE)
  const foreign = notice.sendPauseNotice('foreign_input')
  assert.match(foreign.body, /输入框里有不是她要发的文字，已暂停，请检查微信输入框/)
  assert.match(foreign.body, /我已核对，继续发送/)
  assert.ok(foreign.title.length <= 20)
})

test('K46b：发图片和动图的日志写出发的是什么、停在哪一步、输入框怎么找到的', () => {
  const detail = { reason: 'input_box_missing', media: 'image' }
  assert.equal(diag.sendLogSummary('wechat_send_unconfirmed', detail), '图片 · 找不到微信的输入框，没有粘贴')
  const audit = { outcome: 'held', reason: 'input_not_empty', step: 'not_landed', media: 'sticker', box: 'uia' }
  assert.deepEqual(plain(diag.sendLogItems('wechat_send_reconciled', audit)), [
    { label: '发的是', value: '动图表情' },
    { label: '核对结果', value: '保持暂停' },
    { label: '依据', value: '输入框里还有东西（可能是没发出的图片），没有动它' },
    { label: '停在', value: '按了发送，但没读回这条消息' },
    { label: '输入框', value: '按微信界面控件定位' }
  ])
  // 文字发送不带 media，不多出一项
  assert.equal(diag.sendLogItems('wechat_send_unconfirmed', { reason: 'busy' }).length, 1)
  for (const map of [diag.SEND_MEDIA_TEXT, diag.INPUT_BOX_SOURCE_TEXT]) for (const value of Object.values(map)) assert.doesNotMatch(value, /\$\{|\{\{/)
})
