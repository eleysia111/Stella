/**
 * UI 防漂移守卫（积木规范 §6）。只用 node:test 与 fs，文本扫描。
 *
 * 棘轮：tests/ui-guard.baseline.json 记录「文件 → 规则 → 次数」。
 * 次数只许减少不许增加；新文件必须为 0；某文件次数降了，基线也必须同步降下来。
 * 重新生成基线（仅在规则本身调整时使用，不得用来放行新违规）：
 *   node tests/ui-guard.test.mjs --write-baseline
 */
import assert from 'node:assert/strict'
import { readdir, readFile, writeFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import path from 'node:path'
import test from 'node:test'

const root = fileURLToPath(new URL('..', import.meta.url))
const srcDir = path.join(root, 'src')
const baselineFile = path.join(root, 'tests', 'ui-guard.baseline.json')

/** 积木层与样式层是唯一允许写原生控件、颜色字面量和 px 字号的地方 */
const EXEMPT_DIRS = ['src/components/ui/', 'src/styles/']
/** 3D 星图按 DESIGN.md「3D 记忆星图独立特例」豁免颜色与渐变 */
const THREE_D_EXCEPTION = 'src/components/memory/ConstellationGraph.vue'

const RULES = {
  'raw-control': '禁止裸 <button>/<input>/<select>/<textarea>，改用 @/components/ui 积木',
  'color-literal': '禁止十六进制 / rgb() / rgba() / hsl() 颜色字面量，改用 variables.css 变量',
  'font-size-px': '禁止 font-size: <n>px，改用 --font-size-* 变量',
  'feedback-import': '禁止直接 import ElMessage / ElMessageBox / ElNotification，改用 @/components/ui 的 feedback',
  emoji: '禁止 emoji 字符（模板文本），图标用 @element-plus/icons-vue',
  gradient: '禁止新增 linear-gradient / radial-gradient（渐变已用满 2 种）'
}

// ---------------------------------------------------------------- 文本切分

/** 顶层 <template> 到最后一个 </template>（内部可能嵌套具名插槽 template） */
export function templateOf(source) {
  const start = source.search(/<template[\s>]/)
  const end = source.lastIndexOf('</template>')
  if (start < 0 || end < start) return ''
  return source.slice(start, end)
}

export function stylesOf(source) {
  return [...source.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)].map(match => match[1]).join('\n')
}

/** 去掉注释，避免说明文字里提到的 #fff、<button> 被算成违规 */
function stripComments(text) {
  return text
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/(^|[^:'"`])\/\/[^\n]*/g, '$1')
}

/** 模板里的 #header / #footer 是插槽简写，不是颜色 */
function stripSlotShorthand(template) {
  return template.replace(/\s#[\w-]+(?=[\s>=])/g, ' ')
}

const count = (text, regex) => (text.match(regex) || []).length

// ---------------------------------------------------------------- 规则

const RAW_CONTROL = /<(button|input|select|textarea)[\s>/]/g
const HEX = /(?<![\w&])#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})\b/g
const COLOR_FN = /\b(?:rgba?|hsla?)\(/g
const FONT_SIZE_PX = /font-size\s*:\s*\d+(?:\.\d+)?px/g
const FEEDBACK_IMPORT = /import\s*\{[^}]*\b(?:ElMessage|ElMessageBox|ElNotification)\b[^}]*\}\s*from\s*['"]element-plus['"]/g
const EMOJI = /\p{Extended_Pictographic}/gu
const GRADIENT = /\b(?:linear|radial|conic)-gradient\(/g

/**
 * 扫描单个文件，返回 { 规则: 次数 }，只含次数 > 0 的规则。
 * file 是相对 frontend/ 的 posix 路径。
 */
export function scanFile(file, source) {
  const result = {}
  const add = (rule, n) => {
    if (n > 0) result[rule] = (result[rule] || 0) + n
  }
  const isVue = file.endsWith('.vue')
  const exempt = EXEMPT_DIRS.some(dir => file.startsWith(dir))
  const inBusinessLayer = file.startsWith('src/views/') || file.startsWith('src/components/')
  const clean = stripComments(source)
  const template = isVue ? stripSlotShorthand(stripComments(templateOf(source))) : ''

  if (isVue) add('emoji', count(template, EMOJI))
  if (!inBusinessLayer || exempt) return result

  if (isVue) add('raw-control', count(template, RAW_CONTROL))
  add('feedback-import', count(clean, FEEDBACK_IMPORT))

  // 颜色、字号、渐变：模板内联样式 + <style> + 脚本里的字面量都算
  const styleSurface = isVue ? `${template}\n${stripComments(source.replace(/<template[\s\S]*<\/template>/, ''))}` : clean
  if (file !== THREE_D_EXCEPTION) {
    add('color-literal', count(styleSurface, HEX) + count(styleSurface, COLOR_FN))
    add('gradient', count(styleSurface, GRADIENT))
  }
  add('font-size-px', count(styleSurface, FONT_SIZE_PX))
  return result
}

async function listSources(dir) {
  const entries = await readdir(dir, { withFileTypes: true })
  const files = []
  for (const entry of entries) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) files.push(...(await listSources(full)))
    else if (/\.(vue|ts)$/.test(entry.name) && !entry.name.endsWith('.d.ts')) files.push(full)
  }
  return files
}

export async function scanAll() {
  const report = {}
  for (const full of (await listSources(srcDir)).sort()) {
    const file = path.relative(root, full).split(path.sep).join('/')
    const found = scanFile(file, await readFile(full, 'utf8'))
    if (Object.keys(found).length) report[file] = found
  }
  return report
}

// ---------------------------------------------------------------- 入口

if (process.argv.includes('--write-baseline')) {
  const report = await scanAll()
  await writeFile(baselineFile, `${JSON.stringify(report, null, 2)}\n`, 'utf8')
  const total = Object.values(report).reduce((sum, rules) => sum + Object.values(rules).reduce((a, b) => a + b, 0), 0)
  console.log(`ui-guard 基线已写入：${Object.keys(report).length} 个文件，共 ${total} 处`)
  process.exit(0)
}

test('规则自检：能识别各类违规，也不误伤插槽简写、注释与积木层', () => {
  const sample = `<template>
  <div>
    <!-- <button> 写在注释里不算 -->
    <button>裸按钮</button>
    <input type="text" />
    <template #footer><StellaButton>确定</StellaButton></template>
    <span>⭐ 收藏</span>
  </div>
</template>
<script setup lang="ts">
import { ElMessage, ElTable } from 'element-plus'
</script>
<style scoped>
/* #fff 写在注释里不算 */
.a { color: #F1F5F9; background: rgba(0, 0, 0, 0.3); font-size: 15px; }
.b { background: linear-gradient(90deg, var(--x), var(--y)); }
</style>`
  assert.deepEqual(scanFile('src/views/Sample.vue', sample), {
    emoji: 1,
    'raw-control': 2,
    'feedback-import': 1,
    'color-literal': 2,
    gradient: 1,
    'font-size-px': 1
  })
  assert.deepEqual(scanFile('src/components/ui/StellaSample.vue', sample), { emoji: 1 })
  assert.deepEqual(scanFile('src/components/ui/feedback.ts', "import { ElMessage } from 'element-plus'"), {})
  assert.deepEqual(scanFile(THREE_D_EXCEPTION, sample.replace('⭐ ', '')), {
    'raw-control': 2,
    'feedback-import': 1,
    'font-size-px': 1
  })
})

test('违规次数只减不增（对照 ui-guard.baseline.json）', async () => {
  const baseline = JSON.parse(await readFile(baselineFile, 'utf8'))
  const report = await scanAll()
  const grew = []
  const shrank = []

  for (const [file, rules] of Object.entries(report)) {
    for (const [rule, actual] of Object.entries(rules)) {
      const allowed = baseline[file]?.[rule] ?? 0
      if (actual > allowed) grew.push(`${file} ${rule}: ${allowed} → ${actual}（${RULES[rule]}）`)
    }
  }
  for (const [file, rules] of Object.entries(baseline)) {
    for (const [rule, allowed] of Object.entries(rules)) {
      const actual = report[file]?.[rule] ?? 0
      if (actual < allowed) shrank.push(`${file} ${rule}: ${allowed} → ${actual}`)
    }
  }

  assert.equal(grew.length, 0, `出现新违规：\n${grew.join('\n')}`)
  assert.equal(
    shrank.length,
    0,
    `违规已减少，请把 tests/ui-guard.baseline.json 对应条目同步降下来（棘轮只降不升）：\n${shrank.join('\n')}`
  )
})
