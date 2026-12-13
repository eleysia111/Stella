/**
 * 后端 sidecar EXE 的取用与核对（F14，docs/BACKEND-N7-SIDECAR-CONTRACT.md §5、§6）。
 *
 * EXE 由后端构建，不入库。期望的 SHA256 与配对版本记在已跟踪的 src-tauri/sidecar.json。
 *
 *   node scripts/sidecar.mjs prepare [源路径]   复制到 src-tauri/binaries/ 并核对哈希；源路径缺省用 sidecar.json 的 source
 *   node scripts/sidecar.mjs verify             只核对 src-tauri/binaries/ 里的文件（tauri build 前自动执行）
 *   加 --lock sidecar.release.json              改用发布版的记录（N13：发布版不带角色，sidecar 另行构建）
 *
 * 哈希不一致、文件缺失都以非 0 退出：后端代码变了要后端重建，不拿旧 EXE 凑合。
 */
import { createHash } from 'node:crypto'
import { copyFile, mkdir, readFile } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const tauriDir = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'src-tauri')
const args = process.argv.slice(2)
const lockIndex = args.indexOf('--lock')
const lockName = lockIndex >= 0 ? args.splice(lockIndex, 2)[1] : 'sidecar.json'
if (!['sidecar.json', 'sidecar.release.json'].includes(lockName)) {
  console.error(`未知的 sidecar 记录：${lockName}（只能是 sidecar.json 或 sidecar.release.json）`)
  process.exit(1)
}
const lock = JSON.parse(await readFile(path.join(tauriDir, lockName), 'utf8'))
/** N13：个人版记录没有 flavor；发布版记录与 manifest 都必须写 release，防止拿错 sidecar 打包 */
const expectedFlavor = lockName === 'sidecar.release.json' ? 'release' : undefined
if (lock.flavor !== expectedFlavor) {
  console.error(`${lockName} 的 flavor 应为 ${expectedFlavor ?? '（无）'}，实际 ${lock.flavor ?? '（无）'}`)
  process.exit(1)
}
const target = path.join(tauriDir, 'binaries', lock.binary)

async function sha256(file) {
  return createHash('sha256').update(await readFile(file)).digest('hex')
}

async function check(file) {
  let actual
  try {
    actual = await sha256(file)
  } catch (error) {
    throw new Error(`读不到 sidecar：${file}（${error.code ?? error.message}）。先运行 npm run sidecar:prepare`)
  }
  if (actual !== lock.sha256) {
    throw new Error(`sidecar 哈希不一致：${file}\n  期望 ${lock.sha256}\n  实际 ${actual}\n后端代码有变化时要后端重建并更新 sidecar.json`)
  }
}

/**
 * N7 契约 §5：EXE、同名 .sha256、manifest.json 必须来自同一次成功构建。
 * 取用时一并核对：校验文件与 manifest 的摘要、manifest 绑定的 API / Core 提交、构建时工作树干净。
 */
async function checkSiblings(exe) {
  const checksum = (await readFile(`${exe}.sha256`, 'utf8')).trim()
  if (checksum !== `${lock.sha256}  ${lock.binary}`) {
    throw new Error(`同目录的 .sha256 与 sidecar.json 不一致：${checksum}`)
  }
  const manifest = JSON.parse(await readFile(path.join(path.dirname(exe), 'manifest.json'), 'utf8'))
  const expected = { sha256: lock.sha256, api_revision: lock.api_revision, core_revision: lock.core_revision, protocol: lock.protocol }
  for (const [key, value] of Object.entries(expected)) {
    if (manifest[key] !== value) throw new Error(`manifest.json 的 ${key} 与 sidecar.json 不一致：${manifest[key]}`)
  }
  if (manifest.api_worktree_dirty !== false) throw new Error('manifest.json 显示构建时 API 工作树不干净，不能用于 F14 封装')
  if (manifest.flavor !== expectedFlavor) {
    throw new Error(`manifest.json 的 flavor 是 ${manifest.flavor ?? '（个人版）'}，与 ${lockName} 不一致`)
  }
}

/**
 * D28 §7（K58）：ffmpeg.exe 作为 Tauri externalBin 放在 sidecar 旁边，安装后是安装目录里的 ffmpeg.exe；
 * GPLv3 文本与源码获取说明作为资源放在它旁边。缺任何一个、哈希不对都失败，不打没有 ffmpeg 的包。
 * 来源是后端用 backend/packaging/ffmpeg_bin.py 从 wheelhouse 里锁定版本的 imageio-ffmpeg wheel 取出的文件。
 */
const ffmpegFiles = () => {
  if (!lock.ffmpeg) throw new Error('sidecar.json 缺少 ffmpeg 条目（D28 §7）')
  return [[lock.ffmpeg.binary, lock.ffmpeg.sha256], ...Object.entries(lock.ffmpeg.notices)]
}

async function checkFfmpeg(dir) {
  for (const [name, expected] of ffmpegFiles()) {
    const file = path.join(dir, name)
    let actual
    try {
      actual = await sha256(file)
    } catch (error) {
      throw new Error(`读不到 ffmpeg 文件：${file}（${error.code ?? error.message}）。先运行 python backend/packaging/ffmpeg_bin.py --wheelhouse <wheelhouse>，再 npm run sidecar:prepare`)
    }
    if (actual !== expected) {
      throw new Error(`ffmpeg 文件哈希不一致：${file}\n  期望 ${expected}\n  实际 ${actual}`)
    }
  }
}

async function prepareFfmpeg() {
  const from = lock.ffmpeg?.source
  await checkFfmpeg(from)
  for (const [name] of ffmpegFiles()) await copyFile(path.join(from, name), path.join(path.dirname(target), name))
  await checkFfmpeg(path.dirname(target))
}

const [command, source] = args
try {
  if (command === 'prepare') {
    const from = source ?? lock.source
    await check(from)
    await checkSiblings(from)
    await mkdir(path.dirname(target), { recursive: true })
    await copyFile(from, target)
    await check(target)
    await prepareFfmpeg()
    console.log(`sidecar 已就位：${target}\n  sha256 ${lock.sha256}（API ${lock.api_revision.slice(0, 7)}，Core ${lock.core_revision.slice(0, 7)}）\n  ffmpeg ${lock.ffmpeg.sha256}`)
  } else if (command === 'verify') {
    await check(target)
    await checkFfmpeg(path.dirname(target))
    console.log(`sidecar 哈希核对通过：${lock.sha256}；ffmpeg 与许可证文件核对通过：${lock.ffmpeg.sha256}`)
  } else {
    throw new Error('用法：node scripts/sidecar.mjs prepare [源路径] | verify  [--lock sidecar.release.json]')
  }
} catch (error) {
  console.error(error.message)
  process.exit(1)
}
