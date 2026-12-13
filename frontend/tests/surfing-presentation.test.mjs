/**
 * G37 冲浪页的文案纯函数：UP 主链接解析、分区名、登录与停用说明、念头的时间行（Asia/Shanghai）。
 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const srcRoot = new URL('../src/', import.meta.url)

async function load(path, deps = {}) {
  const source = await readFile(new URL(path, srcRoot), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }
  })
  const module = { exports: {} }
  vm.runInNewContext(outputText, {
    module,
    exports: module.exports,
    require: specifier => {
      if (deps[specifier]) return deps[specifier]
      throw new Error(`unexpected require ${specifier}`)
    },
    Object, Array, String, Number, Boolean, JSON, Math, Date, Map, Set, RegExp, Intl, Error
  }, { filename: path })
  return module.exports
}

const time = await load('utils/time.ts')
const surfing = await load('utils/surfingPresentation.ts', { '@/utils/time': time })
const plain = value => JSON.parse(JSON.stringify(value))

test('UP 主：纯数字和空间链接都取出数字，去重；认不出的原样列出', () => {
  assert.deepEqual(plain(surfing.parseUpUids('546195\nhttps://space.bilibili.com/946974?spm_id_from=333\nspace.bilibili.com/546195/video， m.space.bilibili.com/12 abc')),
    { uids: ['546195', '946974', '12'], invalid: ['abc'] })
  assert.deepEqual(plain(surfing.parseUpUids('   ')), { uids: [], invalid: [] })
  assert.deepEqual(plain(surfing.parseUpUids('https://www.bilibili.com/video/BV1xx 123456789012345678901')).invalid,
    ['https://www.bilibili.com/video/BV1xx', '123456789012345678901'], '视频链接和超过 20 位的数字都不算')
})

test('分区名：表里有的给中文，没有的显示「分区 N」', () => {
  assert.equal(surfing.zoneLabel(36), '知识')
  assert.equal(surfing.zoneLabel(999), '分区 999')
  assert.equal(new Set(surfing.BILIBILI_ZONES.map(zone => zone.value)).size, surfing.BILIBILI_ZONES.length)
})

test('登录、停用与扫码失败的说明按 Asia/Shanghai 写时间；风险提示原文不变', () => {
  assert.equal(surfing.loginStateText('logged_in', '2026-12-10T02:05:00Z'), '已登录（12/10 10:05 扫码）')
  assert.equal(surfing.loginStateText('expired', null), '登录已失效，已退回匿名')
  assert.equal(surfing.pauseText(null, null), null)
  assert.equal(surfing.pauseText('2026-12-11T10:30:00Z', 'risk_control'), 'B 站来源暂停到 12/11 18:30：B 站触发了风控。到时间会自动恢复，不用做什么。')
  assert.match(surfing.pauseText('2026-12-11T10:30:00Z', 'mystery'), /出现了没登记的问题/)
  assert.equal(surfing.loginUnavailableText('BUDGET_EXHAUSTED', '2026-12-10T03:00:00Z'), 'B 站这一小时的请求次数用完了，请在 12/10 11:00 之后再扫码')
  assert.match(surfing.loginUnavailableText('PAUSED', null), /停用结束 之后再扫码/)
  assert.match(surfing.loginUnavailableText('UPSTREAM_ERROR', null), /B 站连不上/)
  assert.equal(surfing.BILIBILI_RISK_TEXT, 'B 站对自动化访问有风控，可能限制账号。建议用小号登录；凭证只存在这台电脑上，用 Windows DPAPI 加密，随时可以退出并删除。')
})

test('念头的时间行：读到时间、分享人数、过期时间', () => {
  assert.equal(surfing.thoughtMetaText({ created_at: '2026-12-10T01:12:00Z', expires_at: '2026-12-17T01:12:00Z', status: 'shared', shared_count: 2 }),
    '12/10 09:12 读到 · 分享给 2 个人 · 12/17 09:12 过期')
  assert.equal(surfing.thoughtMetaText({ created_at: '2026-12-01T01:12:00Z', expires_at: '2026-12-08T01:12:00Z', status: 'expired', shared_count: 0 }),
    '12/1 09:12 读到 · 12/8 09:12 过期了')
  assert.equal(surfing.thoughtSourceText('rss'), '其他来源')
})

test('D28 §5：watched 的标签；没有 watched 不显示，未登记的值显示「看法未知」', () => {
  assert.equal(surfing.thoughtWatchedText('native'), '看了视频和声音')
  assert.equal(surfing.thoughtWatchedText('frames'), '看了画面')
  assert.equal(surfing.thoughtWatchedText('text_only'), '只看了文字')
  assert.equal(surfing.thoughtWatchedText(null), null)
  assert.equal(surfing.thoughtWatchedText(undefined), null)
  assert.equal(surfing.thoughtWatchedText('hologram'), '看法未知')
})

test('D28 §4.2：视频输入测试的结论；只有「通过且仍适用」才能打开原生视频', () => {
  const base = { provider_id: 'relay', model: 'gemini-2.5-flash', tested_at: '2026-12-12T02:30:00Z', elapsed_ms: 17240, usage: { prompt_tokens: 236, completion_tokens: 12 } }
  const untested = surfing.videoTestSummary({ status: 'untested' })
  assert.equal(untested.ready, false)
  assert.equal(untested.status, null)
  assert.equal(surfing.videoTestSummary(null).title, '还没测过')

  const passed = surfing.videoTestSummary({ ...base, status: 'passed', valid: true, reason: null })
  assert.equal(passed.ready, true)
  assert.equal(passed.status, 'success')
  assert.match(passed.detail, /gemini-2\.5-flash，12\/12 10:30 测的，用了 17 秒/, '时间按 Asia/Shanghai')

  const stale = surfing.videoTestSummary({ ...base, status: 'passed', valid: false, reason: null })
  assert.equal(stale.ready, false)
  assert.equal(stale.title, '结果已经不适用')

  const failed = surfing.videoTestSummary({ ...base, status: 'failed', valid: true, reason: 'wrong_order' })
  assert.equal(failed.status, 'error')
  assert.match(failed.detail, /颜色的先后顺序答错了/)
  assert.match(failed.detail, /故事板/)

  const unknown = surfing.videoTestSummary({ ...base, status: 'inconclusive', valid: true, reason: 'something_new' })
  assert.equal(unknown.status, 'warning')
  assert.match(unknown.detail, /原因：something_new/)
  for (const reason of ['wrong_order', 'rejected', 'truncated', 'no_answer', 'http_error', 'timeout', 'decoder_missing']) {
    assert.ok(surfing.VIDEO_TEST_REASON_TEXT[reason], `${reason} 要有中文说明`)
  }
})

test('D28：429 的再测时间与原生视频开关的说明', () => {
  assert.equal(surfing.videoTestTooSoonText('2026-12-12T02:31:00Z'), '两次测试至少隔一分钟，12/12 10:31 之后可以再测')
  assert.equal(surfing.videoTestTooSoonText(undefined), '两次测试至少隔一分钟，稍后再测')
  assert.match(surfing.nativeVideoHint({ watch_frames: false, native_video: true, native_video_ready: true }, true), /不下载视频/)
  assert.match(surfing.nativeVideoHint({ watch_frames: true, native_video: true }, false), /只用于她自己刷 B 站/, '开着但失效时由页面的提醒框说明')
  assert.match(surfing.nativeVideoHint({ watch_frames: true, native_video: false, native_video_ready: false }, false), /先在下面通过一次/)
  assert.match(surfing.nativeVideoHint({ watch_frames: true, native_video: false, native_video_ready: false }, true), /微信里的链接一律用故事板/)
})
