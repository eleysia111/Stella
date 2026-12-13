/**
 * G29（v1.1.8 K35）：主动消息这一轮为什么没跑、被隐藏的事件是哪一步，按 detail 换成一句话。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const srcRoot = new URL('../src/', import.meta.url)

async function load(path, deps = {}) {
  const source = await readFile(new URL(path, srcRoot), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
  const module = { exports: {} }
  vm.runInNewContext(outputText, {
    module, exports: module.exports,
    require: specifier => {
      if (deps[specifier]) return deps[specifier]
      throw new Error(`unexpected require ${specifier}`)
    },
    Object, Array, String, Number, Boolean, JSON, Math, Date, Map, Set, RegExp, Intl, Error
  }, { filename: path })
  return module.exports
}

const time = await load('utils/time.ts')
const lib = await load('utils/logDetailText.ts', { './time': time })
const now = new Date('2026-12-02T10:00:00+08:00')

test('主动消息连续失败：写「暂停一会儿再试」和再试时间（今天只写时刻，跨天写日期）', () => {
  assert.equal(lib.logDetailMessage('proactive_snapshot_skipped', { reason: 'global_delivery_failure_circuit', retry_at: '2026-12-02T10:30:00+08:00' }, now),
    '主动消息连续失败，暂停一会儿再试（今天 10:30 再试）')
  assert.equal(lib.logDetailMessage('proactive_snapshot_skipped', { reason: 'quiet_hours', retry_at: '2026-12-03T08:00:00+08:00' }, now),
    '现在是夜间免打扰时段，主动消息先停着（12/3 08:00 再试）')
  assert.equal(lib.logDetailMessage('proactive_snapshot_skipped', { reason: 'disabled' }, now), '主动消息没有打开，这一轮不检查')
})

test('retry_at 按上海时间显示，与本机时区无关；解析不了就不写时间', () => {
  assert.equal(lib.logDetailMessage('proactive_snapshot_skipped', { reason: 'snapshot_provider_failure_circuit', retry_at: '2026-12-02T02:05:00Z' }, now),
    '连续几次读不出主动消息要用的状态，暂停一会儿再试（今天 10:05 再试）')
  assert.equal(lib.logDetailMessage('proactive_snapshot_skipped', { reason: 'global_delivery_failure_circuit', retry_at: 'soon' }, now),
    '主动消息连续失败，暂停一会儿再试')
})

test('被隐藏的事件有 step 时按 step 说；未登记的 reason / step 返回 null，不猜', () => {
  assert.equal(lib.logDetailMessage('runtime_event_redacted', { step: 'memory_extraction' }, now), '记忆提取失败，稍后会重试')
  assert.equal(lib.logDetailMessage('runtime_event_redacted', { step: 'brand_new' }, now), null)
  assert.equal(lib.logDetailMessage('runtime_event_redacted', {}, now), null)
  assert.equal(lib.logDetailMessage('proactive_snapshot_skipped', { reason: 'brand_new' }, now), null)
  assert.equal(lib.logDetailMessage('stella_inbound_failed', { step: 'memory_extraction' }, now), null)
})

test('D26 自然收尾：不回、轻收尾、改判都写成一句话，带上原因；G2 降成轻收尾单独说', () => {
  assert.equal(lib.logDetailMessage('reply_skipped_natural_end', { reason: 'goodnight', decided_by: 'model' }, now),
    '她觉得这段聊天自然结束了（互道了晚安），这条没有回')
  assert.equal(lib.logDetailMessage('reply_skipped_natural_end', { reason: 'ack_after_linger' }, now),
    '她觉得这段聊天自然结束了（已经收过尾，对方只回了附和），这条没有回')
  assert.equal(lib.logDetailMessage('reply_closure_linger', { reason: 'busy' }, now), '她简短收了个尾（对方说去忙了）')
  assert.equal(lib.logDetailMessage('reply_closure_overridden', { from: 'close', to: 'continue', guard: 'G1' }, now),
    '她想收尾，但对方在提问，照常回复了')
  assert.equal(lib.logDetailMessage('reply_closure_overridden', { from: 'linger', to: 'continue', guard: 'G5' }, now),
    '她想收尾，但离她上一次说话隔了很久，算新开的话题，照常回复了')
  assert.equal(lib.logDetailMessage('reply_closure_overridden', { from: 'close', to: 'linger', guard: 'G2' }, now),
    '她想不回，但对方请她帮忙或叫了她，改为简短回一句')
  for (const guard of ['G1', 'G2', 'G3', 'G4', 'G5', 'G6']) assert.ok(lib.CLOSURE_GUARD_TEXT[guard])
  // 认不出的不猜，沿用动作名
  assert.equal(lib.logDetailMessage('reply_skipped_natural_end', { reason: 'brand_new' }, now), null)
  assert.equal(lib.logDetailMessage('reply_closure_overridden', { guard: 'G9' }, now), null)
})

test('K42 读不到登录账号：按 step 写成中文，不含 wxid；未登记的 step 不猜', () => {
  assert.equal(lib.logDetailMessage('wechat_account_identity_probe', { step: 'landmark_not_found', process_count: 5, error_type: 'LookupError' }, now),
    '读不到电脑上登录的微信账号：这个版本的微信里找不到账号的位置，可能是微信更新了')
  assert.equal(lib.logDetailMessage('wechat_account_identity_probe', { step: 'brand_new' }, now), null)
  for (const step of ['process_list', 'import_bridge', 'module_not_found', 'open_process', 'image_read', 'landmark_not_found', 'pointer_invalid', 'wxid_invalid', 'no_account_open']) {
    assert.ok(lib.identityStepText(step), step)
  }
  assert.equal(lib.identityStepText(null), null)
})

test('K42：wechatChannel.ts 的 IDENTITY_STEPS、中文说明与 N8 文末 K42 节的表一一对应', async () => {
  const source = await readFile(new URL('api/wechatChannel.ts', srcRoot), 'utf8')
  const steps = [...source.match(/IDENTITY_STEPS = \[([^\]]+)\]/)[1].matchAll(/'(\w+)'/g)].map(m => m[1])
  assert.deepEqual(steps.sort(), Object.keys(lib.IDENTITY_STEP_TEXT).sort())
  const contract = await readFile(new URL('../../docs/N8-WECHATAUTO-CONTRACT.md', srcRoot), 'utf8')
  const section = contract.slice(contract.indexOf('## K42 增量'))
  const documented = [...section.matchAll(/^\| `(\w+)` \|/gm)].map(m => m[1]).filter(step => step !== 'identity_step')
  assert.deepEqual(documented.sort(), steps.sort())
})

test('K69 看视频：分清取视频和看视频两个阶段，带用时；进度写成一步一句；未登记的不猜', () => {
  assert.equal(lib.logDetailMessage('video_watch_failed', { reason: 'network_slow', phase: 'fetch', elapsed_ms: 120400 }, now),
    '没能看完一个视频（取视频时网太慢，取视频的时间用完了一帧都没下到，用了 120 秒）')
  assert.equal(lib.logDetailMessage('video_followup_skipped', { reason: 'timeout', phase: 'watch' }, now),
    '看完后没有接着说（看视频时超时）')
  assert.equal(lib.logDetailMessage('video_watch_failed', { reason: 'download_failed' }, now), '没能看完一个视频（下载失败）')
  assert.equal(lib.logDetailMessage('video_watch_progress', { step: 'download', elapsed_ms: 31000, bytes: 15728640, height: 360 }, now),
    '看视频：视频下载好了，15.0 MB，360p，第 31 秒')
  assert.equal(lib.logDetailMessage('video_watch_progress', { step: 'brand_new' }, now), null)
  assert.equal(lib.logDetailMessage('video_watch_failed', { reason: 'brand_new', phase: 'fetch' }, now), null)
})
