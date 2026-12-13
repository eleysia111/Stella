/**
 * V1.2.1：知识事实的主语不露实体 id（K55 迁移前的老数据里有 `user`、联系人 entity_id）。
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

const { factSubjectText } = await load('utils/factText.ts')

test('事实主语：user 显示「你」，当前联系人或名录里的 id 显示名字，中文名字原样', () => {
  const names = new Map([['wxid_abc123', '小林']])
  const nameOf = id => names.get(id) ?? null
  const selected = { entityId: 'wxid_me', name: '阿青' }
  assert.equal(factSubjectText('user', selected, nameOf), '你')
  assert.equal(factSubjectText(' User ', null, nameOf), '你')
  assert.equal(factSubjectText('wxid_me', selected, nameOf), '阿青')
  assert.equal(factSubjectText('wxid_abc123', selected, nameOf), '小林')
  assert.equal(factSubjectText('用户', selected, nameOf), '用户')
  assert.equal(factSubjectText('', selected, nameOf), '阿青')
})
