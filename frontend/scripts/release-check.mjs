/**
 * 发布前检查（N13 §4 第 1、2 条）：发布版 sidecar 不带角色，前端产物里没有内部数据。
 *
 *   node scripts/release-check.mjs            检查 dist/ 与 sidecar.release.json 指向的 manifest.json
 *
 * 私密的检查词（测试联系人名、自己的邮箱等）写在 scripts/release-check.private.txt，一行一个，
 * 这个文件不入库（.gitignore），免得检查清单本身把它们带进开源仓库。命中时只报文件和规则名，不回显命中的内容。
 * N13 §4 第 3、4 条（干净用户下安装、个人版数据还在）要人工做。
 */
import { readFile, readdir } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), '..')
const problems = []

const RULES = [
  ['邮箱', /[A-Za-z0-9._%+-]+@(?:qq|gmail|163|126|outlook|hotmail|foxmail|icloud|yahoo)\.com/i],
  ['真实 wxid', /wxid_(?!invalid\b|xxx\b)[A-Za-z0-9]{6,}/],
  ['本机用户目录', /[A-Za-z]:\\?Users\\?[A-Za-z]/],
  ['本机项目路径', /[A-Za-z]:[\/]+project/i],
  ['fixture 地址', /127\.0\.0\.1:8766/],
  ['开发页面', /\/dev\/bricks/],
  ['fixture 文件', /memory-2\.0-fixture/],
  ['内部测试角色', /shiroha|白羽|baiyu/i],
]
/** 发布版不带任何角色（N13）：文件名也查，图片之类的二进制内容扫不到 */
const NAME_RULE = /shiroha|baiyu|白羽/i

async function privateRules() {
  let text
  try {
    text = await readFile(path.join(root, 'scripts', 'release-check.private.txt'), 'utf8')
  } catch (error) {
    if (error.code === 'ENOENT') return []
    throw error
  }
  return text.split(/\r?\n/).map(line => line.trim()).filter(line => line && !line.startsWith('#'))
    .map((literal, index) => [`私密词 #${index + 1}`, literal])
}

async function* files(dir) {
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) yield* files(full)
    else if (/\.(js|mjs|css|html|json|map|txt|svg)$/i.test(entry.name)) yield full
  }
}

async function* allFiles(dir) {
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) yield* allFiles(full)
    else yield full
  }
}

async function checkDist(extra) {
  const dist = path.join(root, 'dist')
  let count = 0
  for await (const name of allFiles(dist)) {
    if (NAME_RULE.test(path.relative(dist, name))) problems.push(`${path.relative(root, name)}：内部测试角色的文件`)
  }
  for await (const file of files(dist)) {
    const text = await readFile(file, 'utf8')
    count += 1
    for (const [name, rule] of RULES) if (rule.test(text)) problems.push(`${path.relative(root, file)}：${name}`)
    for (const [name, literal] of extra) {
      if (text.toLowerCase().includes(literal.toLowerCase())) problems.push(`${path.relative(root, file)}：${name}`)
    }
  }
  if (count === 0) problems.push('dist/ 是空的，先运行 npm run build')
  return count
}

async function checkSidecar() {
  const lock = JSON.parse(await readFile(path.join(root, 'src-tauri', 'sidecar.release.json'), 'utf8'))
  if (lock.flavor !== 'release') problems.push('sidecar.release.json 的 flavor 不是 release')
  const manifest = JSON.parse(await readFile(path.join(path.dirname(lock.source), 'manifest.json'), 'utf8'))
  if (manifest.sha256 !== lock.sha256) problems.push('发布版 manifest.json 与 sidecar.release.json 的哈希不一致')
  if (manifest.flavor !== 'release') problems.push('发布版 manifest.json 的 flavor 不是 release')
  const leaked = (manifest.resources ?? []).filter(name => /^stella\/roles\/[^/]+\//.test(name))
  if (leaked.length) problems.push(`发布版 sidecar 带了角色文件：${leaked[0]} 等 ${leaked.length} 个`)
  return manifest.resources?.length ?? 0
}

try {
  const extra = await privateRules()
  const scanned = await checkDist(extra)
  const resources = await checkSidecar()
  if (problems.length) {
    console.error(`发布前检查没通过（${problems.length} 项）：\n  ${problems.join('\n  ')}`)
    process.exit(1)
  }
  console.log(`发布前检查通过：前端产物 ${scanned} 个文件（通用规则 ${RULES.length} 条、私密词 ${extra.length} 条），发布版 sidecar 资源 ${resources} 个、没有角色文件`)
} catch (error) {
  console.error(`发布前检查失败：${error.message}`)
  process.exit(1)
}
