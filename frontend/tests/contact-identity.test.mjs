/**
 * G32（D25）：联系人身份块的解析纯函数。名字永远非空，wxid 不当名字。
 * 与 memory-presentation.test.mjs 一样把 TS 源码转成 CommonJS 放进 vm 里跑。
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
    Object, Array, String, Number, Boolean, JSON, Math, Date, Map, Set, RegExp, Error
  }, { filename: path })
  return module.exports
}

const contacts = await load('api/contacts.ts', {
  './client': { apiClient: {} },
  './endpoints': { API_ENDPOINTS: {} },
  './response': {}
})

test('脱敏 ID 按 D25 第 4 级写：人「微信用户 ··末4位」，群「群聊 ··末4位」', () => {
  assert.equal(contacts.maskedContactName('wxid_chat_only_ayu'), '微信用户 ··_ayu')
  assert.equal(contacts.maskedContactName('fixture_badminton@chatroom'), '群聊 ··nton')
  assert.equal(contacts.maskedContactName('12345678', 'group'), '群聊 ··5678')
})

test('身份块：后端给了名字就用后端的，来源原样保留', () => {
  const identity = contacts.contactIdentityOf({
    entity_id: 'wxid_x', display_name: ' 林晓 ', display_name_source: 'channel_remark', kind: 'person',
    avatar: { url: '/api/v1/contacts/wxid_x/avatar?role_id=r', updated_at: '2026-12-05T08:00:00+00:00' }
  })
  assert.deepEqual({ ...identity, avatar: { ...identity.avatar } }, {
    entity_id: 'wxid_x', display_name: '林晓', display_name_source: 'channel_remark', kind: 'person',
    avatar: { url: '/api/v1/contacts/wxid_x/avatar?role_id=r', updated_at: '2026-12-05T08:00:00+00:00' }
  })
  assert.equal(contacts.contactIdentityOf({ entity_id: 'wxid_x', display_name: '小徐', display_name_source: 'channel_group_nickname' }).display_name_source, 'channel_group_nickname')
})

test('身份块：没有名字、或名字就是 wxid 本身，都显示脱敏 ID，不把 wxid 当名字', () => {
  for (const raw of [
    { entity_id: 'wxid_abcd1234' },
    { entity_id: 'wxid_abcd1234', display_name: '' },
    { entity_id: 'wxid_abcd1234', display_name: 'wxid_abcd1234', display_name_source: 'channel_nickname' }
  ]) {
    const identity = contacts.contactIdentityOf(raw)
    assert.equal(identity.display_name, '微信用户 ··1234')
    assert.equal(identity.display_name_source, 'masked_id')
    assert.equal(identity.avatar, null)
  }
  const group = contacts.contactIdentityOf({ entity_id: 'abc9876@chatroom' })
  assert.equal(group.kind, 'group')
  assert.equal(group.display_name, '群聊 ··9876')
})

test('身份块：没有 entity_id 的行不收；认不出的来源当作昵称；空 url 的头像当作没有', () => {
  assert.equal(contacts.contactIdentityOf({ display_name: '谁' }), null)
  assert.equal(contacts.contactIdentityOf(null), null)
  const identity = contacts.contactIdentityOf({ entity_id: 'wxid_y', display_name: '阿宇', display_name_source: 'whatever', avatar: { url: '' } })
  assert.equal(identity.display_name_source, 'channel_nickname')
  assert.equal(identity.avatar, null)
})

test('出现过的群：保持后端顺序，缺 entity_id 的项丢掉，群名缺了按群的脱敏写法', () => {
  const groups = contacts.contactGroupsOf([
    { entity_id: 'a1@chatroom', display_name: '周末羽毛球', display_name_source: 'channel_nickname', last_seen_at: '2026-12-04T12:30:00+00:00' },
    { display_name: '没有 ID' },
    { entity_id: 'zz00b2c3' }
  ])
  assert.deepEqual(groups.map(group => ({ ...group })), [
    { entity_id: 'a1@chatroom', display_name: '周末羽毛球', display_name_source: 'channel_nickname', last_seen_at: '2026-12-04T12:30:00+00:00' },
    { entity_id: 'zz00b2c3', display_name: '群聊 ··b2c3', display_name_source: 'masked_id', last_seen_at: null }
  ])
  assert.equal(contacts.contactGroupsOf(undefined).length, 0)
})

test('D26 §8 收尾记录：形状完整才收，否则当作没有收尾', () => {
  const closure = contacts.conversationClosureOf({
    state: 'closed', reason: 'goodnight', summary: ' 昨晚 23:40 双方道了晚安 ',
    decided_at: '2026-12-05T15:40:00+00:00', proactive_hold_until: '2026-12-05T23:00:00+00:00'
  })
  assert.equal(closure.state, 'closed')
  assert.equal(closure.summary, '昨晚 23:40 双方道了晚安')
  assert.equal(closure.proactive_hold_until, '2026-12-05T23:00:00+00:00')
  assert.equal(contacts.conversationClosureOf(null), null)
  assert.equal(contacts.conversationClosureOf({ state: 'paused', summary: 'x', decided_at: 'y' }), null)
  assert.equal(contacts.conversationClosureOf({ state: 'linger', summary: '', decided_at: 'y' }), null)
  assert.equal(contacts.conversationClosureOf({ state: 'linger', reason: 'busy', summary: '今天 14:05 对方去忙了', decided_at: 'y' }).proactive_hold_until, null)
})
