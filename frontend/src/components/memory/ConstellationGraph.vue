<template>
  <div class="constellation">
    <div ref="canvasHost" class="canvas-host" aria-label="三维记忆星图"></div>

    <!-- HUD：统计 + 控制 -->
    <div class="hud hud-left">
      <p class="hud-stat">
        已加载 <strong>{{ data?.nodes.length ?? 0 }}</strong> / {{ data?.total_estimate ?? 0 }} 节点
        <span class="hud-sep">·</span>
        <strong>{{ data?.edges.length ?? 0 }}</strong> 条关联边
      </p>
      <p v-if="data?.truncated || data?.edges_truncated" class="hud-note">
        数据已截断，可调高节点上限查看
      </p>
      <p class="hud-note muted">空间位置为稳定散布，不代表语义相似度</p>
    </div>

    <div class="hud hud-right">
      <div class="hud-toggle">
        <StellaCheckbox :model-value="includeDormant" label="显示休眠记忆" @update:model-value="onDormantChange" />
      </div>
      <div class="hud-toggle">
        <StellaCheckbox
          :model-value="autoRotate"
          label="缓慢公转"
          :disabled="reducedMotion"
          @update:model-value="onAutoRotateChange"
        />
      </div>
      <div class="hud-slider">
        <span>节点上限 {{ limit }}</span>
        <!-- @change 透传给 ElSlider：拖动结束才重新加载，与原生 range 的 change 一致 -->
        <StellaSlider
          v-model="limit"
          :min="100"
          :max="500"
          :step="50"
          ariaLabel="节点上限"
          @change="reload"
        />
      </div>
      <div class="hud-actions">
        <StellaButton size="sm" class="hud-btn" @click="zoomInner">拉近看内圈</StellaButton>
        <StellaButton size="sm" class="hud-btn" @click="resetView">重置视角</StellaButton>
      </div>
    </div>

    <p class="hud-hint">左键拖拽旋转 · 滚轮缩放 · 悬停点亮星轨 · 点击聚焦并查看详情</p>

    <!-- 悬浮毛玻璃卡片 -->
    <div
      v-if="hovered"
      class="node-tooltip"
      :style="{ left: `${tooltip.x}px`, top: `${tooltip.y}px` }"
      role="tooltip"
    >
      <p v-if="hoveredOrnament" class="tip-ornament">{{ hoveredOrnament }}</p>
      <p class="tip-label">{{ hovered.label }}</p>
      <div class="tip-meta">
        <span class="tip-tag" :class="`layer-${hovered.layer}`">{{ layerText(hovered.layer) }}</span>
        <span class="tip-tag">{{ visualKindText(hovered.visual_kind) }}</span>
        <span v-if="hovered.dormant" class="tip-tag dormant">已休眠</span>
      </div>
      <dl class="tip-grid">
        <dt>发生时间</dt>
        <dd>{{ formatDate(hovered.occurred_at) }}</dd>
        <dt>重要度</dt>
        <dd>{{ percent(hovered.importance) }}</dd>
        <dt>光晕权重</dt>
        <dd>{{ percent(hovered.glow_weight) }}</dd>
      </dl>
      <p class="tip-hint">{{ drilldownHint(hovered.drilldown) }}</p>
    </div>

    <div v-if="loading" class="overlay-state">正在构建星图…</div>
    <div v-else-if="error" class="overlay-state overlay-error" role="alert">
      <p class="overlay-message">{{ error }}</p>
      <StellaButton size="sm" class="overlay-retry" @click="reload">重试</StellaButton>
    </div>
    <div v-else-if="!data || data.nodes.length === 0" class="overlay-state">
      这个角色还没有可展示的记忆节点
    </div>
  </div>
</template>

<script setup lang="ts">
import { formatProjectDateTime } from '@/utils/time'
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import {
  getConstellation,
  type ConstellationData,
  type ConstellationNode,
  type ConstellationLayer,
  type ConstellationVisualKind,
  type ConstellationDrilldown,
  type EdgeKind
} from '@/api/constellation'
import { useRoleContextStore } from '@/stores/roleContext'
import { StellaButton, StellaCheckbox, StellaSlider, type StellaOptionValue } from '@/components/ui'
import { failureText, isCanceled } from '@/api/response'

const emit = defineEmits<{
  drilldown: [node: ConstellationNode]
}>()

const roleContextStore = useRoleContextStore()

const canvasHost = ref<HTMLDivElement | null>(null)
const data = ref<ConstellationData | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const includeDormant = ref(false)
const limit = ref(300)
const autoRotate = ref(true)
const reducedMotion = ref(false)

const hovered = ref<ConstellationNode | null>(null)
const tooltip = reactive({ x: 0, y: 0 })

let loadAbort: AbortController | null = null

// ================================================================
// 视觉参数：DESIGN.md「3D 记忆星图独立特例（v2 星云光核）」
// 权威样板 D:\stella-data\stella-constellation-v4-final.html（午夜星海主题）
// ================================================================

/** B4 归一化坐标 [-1, 1] 放大到星域世界坐标，外圈约 30 */
const WORLD_SCALE = 30

const PALETTE = {
  fog: 0x050914,
  star: [0xfde68a, 0xfbbf24],
  planet: [0xbae6fd, 0xc4b5fd],
  dust: [0x94a3b8, 0x7dd3fc],
  core: 0xe0f2fe,
  halo: 0x38bdf8,
  companion: 0xbae6fd,
  /** 休眠节点颜色向石板灰靠一半，配合 glow_weight 的亮度调制区分休眠 */
  dormantTint: 0x64748b
} as const

const EDGE_COLOR: Record<EdgeKind, number> = {
  promotion: 0xfde68a,
  consolidation: 0x7dd3fc,
  extraction: 0x94a3b8
}
/** 静息态极克制；悬停时关联边点亮，其余乘 EDGE_MUTE_FACTOR 压暗 */
const EDGE_BASE_OPACITY: Record<EdgeKind, number> = {
  promotion: 0.11,
  consolidation: 0.055,
  extraction: 0.04
}
const EDGE_ACTIVE_OPACITY: Record<EdgeKind, number> = {
  promotion: 0.78,
  consolidation: 0.56,
  extraction: 0.46
}
const EDGE_MUTE_FACTOR = 0.22
const EDGE_SEGMENTS = 20

const PULSE_POOL_SIZE = 24
const PULSE_STEP = 0.0085

const CAMERA_HOME = new THREE.Vector3(0, 12, 44)
const CAMERA_INNER = new THREE.Vector3(0, 5.2, 18.5)
const FLY_LERP = 0.075
const STATE_LERP = 0.12

type Ornament = 'spike' | 'ring' | 'companion' | 'pure'

const ORNAMENT_LABEL: Record<Ornament, string> = {
  spike: '一等核心星 · 精致星芒',
  ring: '核心记忆 · 星轨微环',
  companion: '核心记忆 · 伴星双核',
  pure: '核心记忆 · 星云光核'
}

/** 场景里一个节点的全部渲染状态（非响应式） */
interface SceneNode {
  data: ConstellationNode
  pos: THREE.Vector3
  baseSize: number
  phase: number
  rotSpeed: number
  /** 由 glow_weight 推出的亮度系数；休眠节点的 0.35 已在 B4 里乘过，这里不再衰减 */
  glow: number
  ornament: Ornament | null
  neighbors: Set<string>
  /** planet / dust 的单层星点 */
  sprite?: THREE.Sprite
  /** star 的组合体：wisp + pin + 装饰 */
  group?: THREE.Group
  ring?: THREE.Line
  orbit?: THREE.Group
  spike?: THREE.Sprite
  /** star 组合体里每个材质的静息不透明度，压暗时按比例缩放 */
  starMaterials?: { material: THREE.Material; base: number }[]
  /** 当前与目标的显示状态，每帧插值 */
  scale: number
  opacity: number
  targetScale: number
  targetOpacity: number
}

interface SceneEdge {
  kind: EdgeKind
  a: SceneNode
  b: SceneNode
  curve: THREE.QuadraticBezierCurve3
  material: THREE.LineBasicMaterial
  baseOpacity: number
}

interface Pulse {
  sprite: THREE.Sprite
  edge: SceneEdge | null
  t: number
}

// ---- 3D 资源（非响应式） ----
let renderer: THREE.WebGLRenderer | null = null
let scene: THREE.Scene | null = null
let camera: THREE.PerspectiveCamera | null = null
let controls: OrbitControls | null = null
let animationId: number | null = null
let clock: THREE.Clock | null = null
const disposables: { dispose: () => void }[] = []

let sceneNodes: SceneNode[] = []
let sceneNodeById = new Map<string, SceneNode>()
let sceneEdges: SceneEdge[] = []
let hitSpheres: THREE.Mesh[] = []
let pulses: Pulse[] = []
let astrolabe: THREE.Group | null = null
let centerCore: THREE.Sprite | null = null
let centerRingInner: THREE.Line | null = null
let centerRingOuter: THREE.Line | null = null

let focused: SceneNode | null = null
let flyCamera: THREE.Vector3 | null = null
let flyTarget: THREE.Vector3 | null = null

/** 上一帧同步过的宿主尺寸，syncSize() 据此判断是否需要重设渲染器 */
let viewportWidth = 0
let viewportHeight = 0
let motionQuery: MediaQueryList | null = null

const raycaster = new THREE.Raycaster()
const pointer = new THREE.Vector2()
let pointerInside = false

const hoveredOrnament = computed(() => {
  const node = hovered.value ? sceneNodeById.get(hovered.value.id) : undefined
  return node?.ornament ? ORNAMENT_LABEL[node.ornament] : null
})

// ---------------- 确定性工具 ----------------

/** FNV-1a + 雪崩混合：同一个 id 永远得到同一组 [0,1) 值，装饰与尺寸不随刷新跳变 */
function hashUnits(id: string): (n: number) => number {
  let hash = 2166136261
  for (let i = 0; i < id.length; i++) {
    hash ^= id.charCodeAt(i)
    hash = Math.imul(hash, 16777619) >>> 0
  }
  return (n: number) => {
    let value = (hash + Math.imul(n, 0x9e3779b1)) >>> 0
    value ^= value >>> 16
    value = Math.imul(value, 0x7feb352d) >>> 0
    value ^= value >>> 15
    return (value >>> 0) / 4294967296
  }
}

/** 远景星尘用固定种子，每次进页面星空一样 */
function seededRandom(seed: number): () => number {
  let s = seed % 2147483647
  return () => ((s = (s * 16807) % 2147483647) - 1) / 2147483646
}

function track<T extends { dispose: () => void }>(resource: T): T {
  disposables.push(resource)
  return resource
}

// ---------------- 程序化贴图（256×256，卸载时随 disposables 释放） ----------------

function makeCanvas(): [HTMLCanvasElement, CanvasRenderingContext2D | null] {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 256
  return [canvas, canvas.getContext('2d')]
}

/** 针尖白核 + 指数柔和衰减光晕 */
function makePinTexture(): THREE.CanvasTexture {
  const [canvas, ctx] = makeCanvas()
  if (ctx) {
    const g = ctx.createRadialGradient(128, 128, 0, 128, 128, 126)
    g.addColorStop(0.0, 'rgba(255,255,255,1)')
    g.addColorStop(0.06, 'rgba(255,255,255,0.95)')
    g.addColorStop(0.16, 'rgba(235,245,255,0.46)')
    g.addColorStop(0.38, 'rgba(180,215,255,0.11)')
    g.addColorStop(0.72, 'rgba(120,170,255,0.025)')
    g.addColorStop(1.0, 'rgba(0,0,0,0)')
    ctx.fillStyle = g
    ctx.fillRect(0, 0, 256, 256)
  }
  return track(new THREE.CanvasTexture(canvas))
}

/** 4 团偏心叠加的有机星云柔雾，避免呆板正圆 */
function makeWispTexture(): THREE.CanvasTexture {
  const [canvas, ctx] = makeCanvas()
  if (ctx) {
    const blobs: [number, number, number, number][] = [
      [128, 128, 108, 0.3],
      [108, 118, 72, 0.22],
      [148, 138, 66, 0.2],
      [122, 146, 56, 0.16]
    ]
    for (const [x, y, r, a] of blobs) {
      const g = ctx.createRadialGradient(x, y, 0, x, y, r)
      g.addColorStop(0, `rgba(255,255,255,${a})`)
      g.addColorStop(0.5, `rgba(210,230,255,${a * 0.34})`)
      g.addColorStop(1, 'rgba(0,0,0,0)')
      ctx.fillStyle = g
      ctx.fillRect(0, 0, 256, 256)
    }
  }
  return track(new THREE.CanvasTexture(canvas))
}

/** 极细主十字 120px + 极弱斜向 46px 的星芒 */
function makeSpikeTexture(): THREE.CanvasTexture {
  const [canvas, ctx] = makeCanvas()
  if (ctx) {
    ctx.save()
    ctx.translate(128, 128)
    const rays: [number, number, number][] = [
      [0, 120, 1.3],
      [Math.PI / 2, 120, 1.3],
      [Math.PI / 4, 46, 0.8],
      [-Math.PI / 4, 46, 0.8]
    ]
    for (const [rot, len, thick] of rays) {
      ctx.save()
      ctx.rotate(rot)
      const g = ctx.createLinearGradient(-len, 0, len, 0)
      g.addColorStop(0.0, 'rgba(255,255,255,0)')
      g.addColorStop(0.38, 'rgba(255,250,235,0.16)')
      g.addColorStop(0.5, 'rgba(255,255,255,0.92)')
      g.addColorStop(0.62, 'rgba(255,250,235,0.16)')
      g.addColorStop(1.0, 'rgba(255,255,255,0)')
      ctx.fillStyle = g
      ctx.fillRect(-len, -thick, len * 2, thick * 2)
      ctx.restore()
    }
    ctx.restore()
  }
  return track(new THREE.CanvasTexture(canvas))
}

function spriteMaterial(map: THREE.Texture, color: THREE.ColorRepresentation, opacity: number): THREE.SpriteMaterial {
  return track(
    new THREE.SpriteMaterial({
      map,
      color,
      transparent: true,
      opacity,
      blending: THREE.AdditiveBlending,
      depthWrite: false
    })
  )
}

function makeRingLine(radius: number, tiltX: number, tiltZ: number, opacity: number, color: THREE.ColorRepresentation): THREE.Line {
  const points: THREE.Vector3[] = []
  for (let i = 0; i <= 96; i++) {
    const a = (i / 96) * Math.PI * 2
    points.push(new THREE.Vector3(Math.cos(a) * radius, 0, Math.sin(a) * radius))
  }
  const line = new THREE.Line(
    track(new THREE.BufferGeometry().setFromPoints(points)),
    track(
      new THREE.LineBasicMaterial({
        color,
        transparent: true,
        opacity,
        blending: THREE.AdditiveBlending,
        depthWrite: false
      })
    )
  )
  line.rotation.set(tiltX, 0, tiltZ)
  return line
}

// ---------------- 销毁 ----------------

function disposeScene() {
  if (animationId !== null) {
    cancelAnimationFrame(animationId)
    animationId = null
  }
  controls?.removeEventListener('start', cancelFly)
  controls?.dispose()
  controls = null
  // 场景已销毁，Tooltip 指向的节点不再存在
  hovered.value = null

  sceneNodes = []
  sceneNodeById = new Map()
  sceneEdges = []
  hitSpheres = []
  pulses = []
  astrolabe = null
  centerCore = null
  centerRingInner = null
  centerRingOuter = null
  focused = null
  flyCamera = null
  flyTarget = null

  // 贴图 / geometry / material 统一走 track() 登记，这里一次性释放
  for (const resource of disposables.splice(0)) resource.dispose()
  scene?.clear()
  clock = null

  if (renderer) {
    renderer.renderLists.dispose()
    renderer.dispose()
    renderer.forceContextLoss()
    renderer.domElement.remove()
    renderer = null
  }
  scene = null
  camera = null
  viewportWidth = 0
  viewportHeight = 0
}

// ---------------- 构建 ----------------

function buildScene(payload: ConstellationData) {
  disposeScene()
  const host = canvasHost.value
  if (!host) return

  const width = host.clientWidth || 1
  const height = host.clientHeight || 1
  viewportWidth = width
  viewportHeight = height

  scene = new THREE.Scene()
  scene.fog = new THREE.FogExp2(PALETTE.fog, 0.011)

  camera = new THREE.PerspectiveCamera(46, width / height, 0.1, 400)
  camera.position.copy(CAMERA_HOME)

  renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true, powerPreference: 'high-performance' })
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
  renderer.setSize(width, height)
  renderer.setClearColor(0x000000, 0)
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  renderer.toneMappingExposure = 1.08
  renderer.domElement.classList.add('constellation-canvas')
  host.appendChild(renderer.domElement)

  controls = new OrbitControls(camera, renderer.domElement)
  controls.enableDamping = true
  controls.dampingFactor = 0.055
  controls.minDistance = 8
  controls.maxDistance = 110
  controls.enablePan = false
  controls.autoRotateSpeed = 0.35
  controls.autoRotate = autoRotate.value && !reducedMotion.value
  // 用户一动手就让出镜头，不和飞镜补间抢
  controls.addEventListener('start', cancelFly)

  const texPin = makePinTexture()
  const texWisp = makeWispTexture()
  const texSpike = makeSpikeTexture()

  buildEnvironment(scene, texPin, texWisp)
  buildNodes(scene, payload, texPin, texWisp, texSpike)
  buildEdges(scene, payload)
  buildPulses(scene, texPin)
  applyHighlight(null)
  // 首帧直接落到静息态，不从 1 插值过去
  for (const node of sceneNodes) {
    node.scale = node.targetScale
    node.opacity = node.targetOpacity
    applyNodeState(node, 0)
  }

  clock = new THREE.Clock()
  animate()
}

/** 远景深空星尘 + 星象仪三环 + 中心伴侣星核 */
function buildEnvironment(target: THREE.Scene, texPin: THREE.Texture, texWisp: THREE.Texture) {
  const rand = seededRandom(20261213)
  const count = 1600
  const positions = new Float32Array(count * 3)
  const colors = new Float32Array(count * 3)
  for (let i = 0; i < count; i++) {
    const r = 75 + rand() * 140
    const theta = rand() * Math.PI * 2
    const phi = Math.acos(2 * rand() - 1)
    positions[i * 3] = r * Math.sin(phi) * Math.cos(theta)
    positions[i * 3 + 1] = r * Math.sin(phi) * Math.sin(theta)
    positions[i * 3 + 2] = r * Math.cos(phi)
    const b = 0.25 + rand() * 0.45
    colors[i * 3] = b * 0.85
    colors[i * 3 + 1] = b * 0.92
    colors[i * 3 + 2] = b
  }
  const geometry = track(new THREE.BufferGeometry())
  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3))
  geometry.setAttribute('color', new THREE.BufferAttribute(colors, 3))
  // 远景星尘不进 hitSpheres，不参与拾取
  target.add(
    new THREE.Points(
      geometry,
      track(
        new THREE.PointsMaterial({
          size: 0.72,
          map: texPin,
          vertexColors: true,
          transparent: true,
          opacity: 0.55,
          depthWrite: false,
          blending: THREE.AdditiveBlending
        })
      )
    )
  )

  astrolabe = new THREE.Group()
  astrolabe.add(makeRingLine(10.5, 0.22, 0.12, 0.1, 0xfde68a))
  astrolabe.add(makeRingLine(19.5, -0.35, 0.18, 0.065, 0x7dd3fc))
  astrolabe.add(makeRingLine(29.0, 0.15, -0.25, 0.04, 0x94a3b8))
  target.add(astrolabe)

  const center = new THREE.Group()
  centerCore = new THREE.Sprite(spriteMaterial(texPin, PALETTE.core, 0.96))
  centerCore.scale.setScalar(4.0)
  const halo = new THREE.Sprite(spriteMaterial(texWisp, PALETTE.halo, 0.34))
  halo.scale.setScalar(13.5)
  centerRingInner = makeRingLine(2.3, 0.65, 0.2, 0.3, 0xbae6fd)
  centerRingOuter = makeRingLine(3.2, -0.45, 0.85, 0.18, 0xfde68a)
  center.add(centerCore, halo, centerRingInner, centerRingOuter)
  target.add(center)
}

/**
 * 恒星四等装饰：按 importance 降序（同分按 id 哈希）排定，
 * 前约 22% 给星芒，其余按 星环 → 伴星 → 纯光核 轮转，三类各约 1/3。
 */
function assignOrnaments(stars: ConstellationNode[]): Map<string, Ornament> {
  const ranked = stars
    .map(node => ({ node, tie: hashUnits(node.id)(7) }))
    .sort((a, b) => b.node.importance - a.node.importance || a.tie - b.tie)
  const spikeCount = ranked.length ? Math.max(1, Math.round(ranked.length * 0.22)) : 0
  const cycle: Ornament[] = ['ring', 'companion', 'pure']
  const result = new Map<string, Ornament>()
  ranked.forEach(({ node }, index) => {
    result.set(node.id, index < spikeCount ? 'spike' : cycle[(index - spikeCount) % cycle.length])
  })
  return result
}

function glowFactor(node: ConstellationNode): number {
  // glow_weight 直接调制亮度：活跃节点通常 0.45–0.8 → 0.8–1，休眠节点（B4 已乘 0.35）明显更暗
  return Math.min(1, Math.max(0.2, 0.35 + node.glow_weight))
}

function buildNodes(
  target: THREE.Scene,
  payload: ConstellationData,
  texPin: THREE.Texture,
  texWisp: THREE.Texture,
  texSpike: THREE.Texture
) {
  const ornaments = assignOrnaments(payload.nodes.filter(node => node.visual_kind === 'star'))
  // 隐形碰撞体：只用于精确拾取，不渲染
  const hitGeometry = track(new THREE.SphereGeometry(1, 8, 8))
  const hitMaterial = track(new THREE.MeshBasicMaterial({ visible: false }))
  const dormantTint = new THREE.Color(PALETTE.dormantTint)

  for (const data of payload.nodes) {
    const unit = hashUnits(data.id)
    const kind = data.visual_kind
    const color = new THREE.Color(PALETTE[kind][unit(1) > 0.35 ? 0 : 1])
    if (data.dormant) color.lerp(dormantTint, 0.5)
    const baseSize =
      kind === 'star' ? 2.25 + unit(2) * 0.85 : kind === 'planet' ? 1.28 + unit(2) * 0.58 : 0.55 + unit(2) * 0.45

    const node: SceneNode = {
      data,
      pos: new THREE.Vector3(data.x, data.y, data.z).multiplyScalar(WORLD_SCALE),
      baseSize,
      phase: unit(3) * Math.PI * 2,
      rotSpeed: (unit(4) - 0.5) * 0.7 + 0.3,
      glow: glowFactor(data),
      ornament: kind === 'star' ? ornaments.get(data.id) ?? 'pure' : null,
      neighbors: new Set(),
      scale: 1,
      opacity: 1,
      targetScale: 1,
      targetOpacity: 1
    }

    if (kind === 'star') {
      target.add(buildStar(node, color, unit, texPin, texWisp, texSpike))
    } else {
      node.sprite = new THREE.Sprite(spriteMaterial(texPin, color, kind === 'dust' ? 0.6 : 0.92))
      node.sprite.position.copy(node.pos)
      node.sprite.scale.setScalar(baseSize)
      target.add(node.sprite)
    }

    const hit = new THREE.Mesh(hitGeometry, hitMaterial)
    hit.position.copy(node.pos)
    hit.scale.setScalar(kind === 'star' ? 1.25 : kind === 'planet' ? 0.72 : 0.42)
    hit.userData.nodeId = data.id
    target.add(hit)
    hitSpheres.push(hit)

    sceneNodes.push(node)
    sceneNodeById.set(data.id, node)
  }
}

function buildStar(
  node: SceneNode,
  color: THREE.Color,
  unit: (n: number) => number,
  texPin: THREE.Texture,
  texWisp: THREE.Texture,
  texSpike: THREE.Texture
): THREE.Group {
  const group = new THREE.Group()
  group.position.copy(node.pos)
  const materials: { material: THREE.Material; base: number }[] = []
  const add = <T extends THREE.Object3D>(object: T, material: THREE.Material, base: number): T => {
    materials.push({ material, base })
    group.add(object)
    return object
  }

  // 所有恒星共享：柔和星云光雾 + 针尖白核
  const wispMaterial = spriteMaterial(texWisp, color, 0.56)
  wispMaterial.rotation = node.phase
  const wisp = add(new THREE.Sprite(wispMaterial), wispMaterial, 0.56)
  wisp.scale.setScalar(node.baseSize * 1.82)

  const pinMaterial = spriteMaterial(texPin, 0xffffff, 0.98)
  const pin = add(new THREE.Sprite(pinMaterial), pinMaterial, 0.98)
  pin.scale.setScalar(node.baseSize * 0.78)

  const tilt = new THREE.Euler(unit(5) * Math.PI, unit(6) * Math.PI, unit(8) * Math.PI)

  if (node.ornament === 'spike') {
    const spikeMaterial = spriteMaterial(texSpike, color.clone().lerp(new THREE.Color(0xffffff), 0.45), 0.88)
    // 固定微倾角，同一颗星每次都一样
    spikeMaterial.rotation = unit(9) * 0.6
    node.spike = add(new THREE.Sprite(spikeMaterial), spikeMaterial, 0.88)
    node.spike.scale.setScalar(node.baseSize * 2.05)
  } else if (node.ornament === 'ring') {
    const ring = makeRingLine(node.baseSize * 0.46, tilt.x, tilt.z, 0.34, color)
    node.ring = add(ring, ring.material as THREE.Material, 0.34)
  } else if (node.ornament === 'companion') {
    const orbit = new THREE.Group()
    orbit.rotation.copy(tilt)
    const orbitLine = makeRingLine(node.baseSize * 0.4, 0, 0, 0.14, PALETTE.companion)
    const moonMaterial = spriteMaterial(texPin, PALETTE.companion, 0.9)
    const moon = new THREE.Sprite(moonMaterial)
    moon.scale.setScalar(node.baseSize * 0.38)
    moon.position.set(node.baseSize * 0.4, 0, 0)
    orbit.add(orbitLine, moon)
    materials.push({ material: orbitLine.material as THREE.Material, base: 0.14 }, { material: moonMaterial, base: 0.9 })
    group.add(orbit)
    node.orbit = orbit
  }

  node.group = group
  node.starMaterials = materials
  return group
}

/** 贝塞尔弧形星轨：控制点沿两端中点向外径向拱起 2–4 */
function buildEdges(target: THREE.Scene, payload: ConstellationData) {
  for (const edge of payload.edges) {
    const a = sceneNodeById.get(edge.source)
    const b = sceneNodeById.get(edge.target)
    // 端点被 limit 截掉的边不渲染，否则会指向场景里不存在的坐标
    if (!a || !b) continue
    a.neighbors.add(b.data.id)
    b.neighbors.add(a.data.id)

    const mid = a.pos.clone().add(b.pos).multiplyScalar(0.5)
    const outward = mid.lengthSq() > 1e-6 ? mid.clone().normalize() : new THREE.Vector3(0, 1, 0)
    mid.add(outward.multiplyScalar(2.0 + hashUnits(edge.id)(1) * 2.0))
    const curve = new THREE.QuadraticBezierCurve3(a.pos, mid, b.pos)

    const baseOpacity = EDGE_BASE_OPACITY[edge.kind]
    const material = track(
      new THREE.LineBasicMaterial({
        color: EDGE_COLOR[edge.kind],
        transparent: true,
        opacity: baseOpacity,
        blending: THREE.AdditiveBlending,
        depthWrite: false
      })
    )
    target.add(new THREE.Line(track(new THREE.BufferGeometry().setFromPoints(curve.getPoints(EDGE_SEGMENTS))), material))
    sceneEdges.push({ kind: edge.kind, a, b, curve, material, baseOpacity })
  }
}

/** 固定大小的流光对象池，只在高亮弧线上流动 */
function buildPulses(target: THREE.Scene, texPin: THREE.Texture) {
  const rand = seededRandom(7)
  for (let i = 0; i < PULSE_POOL_SIZE; i++) {
    const sprite = new THREE.Sprite(spriteMaterial(texPin, 0xffffff, 0))
    sprite.scale.setScalar(0.85)
    sprite.visible = false
    target.add(sprite)
    pulses.push({ sprite, edge: null, t: rand() })
  }
}

// ---------------- 高亮与状态 ----------------

function applyHighlight(active: SceneNode | null) {
  const activeEdges: SceneEdge[] = []
  for (const edge of sceneEdges) {
    if (!active) {
      edge.material.opacity = edge.baseOpacity
    } else if (edge.a === active || edge.b === active) {
      edge.material.opacity = EDGE_ACTIVE_OPACITY[edge.kind]
      activeEdges.push(edge)
    } else {
      edge.material.opacity = edge.baseOpacity * EDGE_MUTE_FACTOR
    }
  }

  pulses.forEach((pulse, index) => {
    const edge = activeEdges[index] ?? null
    pulse.edge = edge
    pulse.sprite.visible = edge !== null
    const material = pulse.sprite.material
    if (edge) {
      material.color.setHex(edge.kind === 'promotion' ? 0xfef08a : 0xe0f2fe)
      material.opacity = 0.95
      pulse.sprite.position.copy(edge.curve.getPoint(pulse.t))
    } else {
      material.opacity = 0
    }
  })

  for (const node of sceneNodes) {
    const rest = node.data.visual_kind === 'dust' ? 0.6 : 0.94
    if (!active) {
      node.targetOpacity = rest
      node.targetScale = 1
    } else if (node === active) {
      node.targetOpacity = 1
      node.targetScale = 1.35
    } else if (active.neighbors.has(node.data.id)) {
      node.targetOpacity = 0.98
      node.targetScale = 1.15
    } else {
      node.targetOpacity = 0.16
      node.targetScale = 0.86
    }
  }
}

/** 把插值后的 scale / opacity 写回 three 对象；breath 是呼吸系数（减少动画时为 0） */
function applyNodeState(node: SceneNode, breath: number) {
  const s = node.scale * (1 + breath)
  const alpha = node.opacity * node.glow
  if (node.sprite) {
    node.sprite.scale.setScalar(node.baseSize * s)
    node.sprite.material.opacity = alpha
  } else if (node.group && node.starMaterials) {
    node.group.scale.setScalar(s)
    // 恒星材质按静息 0.94 归一后整体缩放，压暗时整颗星一起退
    const ratio = alpha / 0.94
    for (const { material, base } of node.starMaterials) material.opacity = Math.min(1, base * ratio)
  }
}

function currentActive(): SceneNode | null {
  const id = hovered.value?.id
  return (id ? sceneNodeById.get(id) : undefined) ?? focused
}

// ---------------- 主循环 ----------------

function animate() {
  animationId = requestAnimationFrame(animate)
  syncSize()
  const t = clock?.getElapsedTime() ?? 0
  const still = reducedMotion.value

  if (!still) {
    if (astrolabe) astrolabe.rotation.y = t * 0.015
    if (centerRingInner) centerRingInner.rotation.z = t * 0.12
    if (centerRingOuter) centerRingOuter.rotation.y = -t * 0.09
    centerCore?.scale.setScalar(3.9 + Math.sin(t * 1.4) * 0.24)
  }

  // 减少动画时状态直接到位，不做补间
  const k = still ? 1 : STATE_LERP
  for (const node of sceneNodes) {
    node.scale += (node.targetScale - node.scale) * k
    node.opacity += (node.targetOpacity - node.opacity) * k
    const breath = still ? 0 : Math.sin(t * 1.5 + node.phase) * (node.data.visual_kind === 'star' ? 0.06 : 0.035)
    applyNodeState(node, breath)
    if (!still) {
      if (node.ring) node.ring.rotation.z += 0.005 * node.rotSpeed
      if (node.orbit) node.orbit.rotation.y += 0.014 * node.rotSpeed
      if (node.spike) node.spike.scale.setScalar(node.baseSize * (1.95 + Math.sin(t * 2.1 + node.phase) * 0.16))
    }
  }

  if (!still) {
    for (const pulse of pulses) {
      if (!pulse.edge) continue
      pulse.t = (pulse.t + PULSE_STEP) % 1
      pulse.sprite.position.copy(pulse.edge.curve.getPoint(pulse.t))
    }
  }

  if (camera && controls && flyCamera && flyTarget) {
    camera.position.lerp(flyCamera, FLY_LERP)
    controls.target.lerp(flyTarget, FLY_LERP)
    if (camera.position.distanceTo(flyCamera) < 0.15) cancelFly()
  }

  controls?.update()
  updateHover()
  if (renderer && scene && camera) renderer.render(scene, camera)
}

// ---------------- 交互 ----------------

function onPointerMove(event: PointerEvent) {
  const host = canvasHost.value
  if (!host) return
  const rect = host.getBoundingClientRect()
  pointer.x = ((event.clientX - rect.left) / rect.width) * 2 - 1
  pointer.y = -((event.clientY - rect.top) / rect.height) * 2 + 1
  pointerInside = true
  tooltip.x = event.clientX - rect.left + 14
  tooltip.y = event.clientY - rect.top + 14
}

function onPointerLeave() {
  pointerInside = false
  setHovered(null)
}

function updateHover() {
  if (!pointerInside || !camera) {
    if (hovered.value) setHovered(null)
    return
  }
  raycaster.setFromCamera(pointer, camera)
  const hit = raycaster.intersectObjects(hitSpheres, false)[0]
  const node = hit ? sceneNodeById.get(hit.object.userData.nodeId as string) ?? null : null
  if (node?.data.id !== hovered.value?.id) setHovered(node?.data ?? null)
}

function setHovered(node: ConstellationNode | null) {
  if (hovered.value?.id === node?.id) return
  hovered.value = node
  if (renderer) renderer.domElement.style.cursor = node ? 'pointer' : ''
  applyHighlight(currentActive())
}

function cancelFly() {
  flyCamera = null
  flyTarget = null
}

/** 飞到指定机位；减少动画时直接到位 */
function flyTo(position: THREE.Vector3, lookAt: THREE.Vector3) {
  if (!camera || !controls) return
  if (reducedMotion.value) {
    camera.position.copy(position)
    controls.target.copy(lookAt)
    controls.update()
    cancelFly()
    return
  }
  flyCamera = position.clone()
  flyTarget = lookAt.clone()
}

function focusNode(node: SceneNode) {
  focused = node
  applyHighlight(currentActive())
  const direction = node.pos.clone()
  if (direction.lengthSq() < 0.01) direction.set(0, 0, 1)
  direction.normalize()
  flyTo(node.pos.clone().add(direction.multiplyScalar(10.5)).add(new THREE.Vector3(0, 2.2, 0)), node.pos)
  setAutoRotate(false)
}

function clearFocus() {
  focused = null
  applyHighlight(currentActive())
}

function resetView() {
  clearFocus()
  flyTo(CAMERA_HOME, new THREE.Vector3(0, 0, 0))
}

function zoomInner() {
  flyTo(CAMERA_INNER, new THREE.Vector3(0, 0, 0))
}

function setAutoRotate(value: boolean) {
  autoRotate.value = value
  if (controls) controls.autoRotate = value && !reducedMotion.value
}

function onAutoRotateChange(value: boolean | StellaOptionValue[]) {
  setAutoRotate(value === true)
}

async function load() {
  const context = roleContextStore.context
  if (!context) {
    data.value = null
    error.value = null
    disposeScene()
    return
  }

  loadAbort?.abort()
  const controller = (loadAbort = new AbortController())
  loading.value = true
  error.value = null

  try {
    const payload = await getConstellation(
      {
        roleId: context.role_id,
        limit: limit.value,
        includeDormant: includeDormant.value
      },
      controller.signal
    )
    if (controller.signal.aborted) return
    data.value = payload
    await nextTick()
    buildScene(payload)
  } catch (failure) {
    if (!isCanceled(failure) && !controller.signal.aborted) {
      error.value = failureText(failure)
      disposeScene()
    }
  } finally {
    if (loadAbort === controller) loading.value = false
  }
}

function onDormantChange(value: boolean | StellaOptionValue[]) {
  includeDormant.value = value === true
  reload()
}

function reload() {
  setHovered(null)
  void load()
}

// ---- 交互：点击聚焦 + 下钻 ----
let downPoint: { x: number; y: number } | null = null

function onPointerDown(event: PointerEvent) {
  downPoint = { x: event.clientX, y: event.clientY }
}

function onPointerUp(event: PointerEvent) {
  if (!downPoint) return
  const moved = Math.hypot(event.clientX - downPoint.x, event.clientY - downPoint.y)
  downPoint = null
  // 拖拽旋转不算点击
  if (moved > 4) return
  const node = hovered.value ? sceneNodeById.get(hovered.value.id) : undefined
  if (node) {
    focusNode(node)
    emit('drilldown', node.data)
  } else if (focused) {
    // 点空白处：取消聚焦并回到全景
    resetView()
  }
}

watch(() => roleContextStore.context, reload, { flush: 'sync' })

onMounted(() => {
  motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
  reducedMotion.value = motionQuery.matches
  motionQuery.addEventListener('change', onMotionChange)

  const host = canvasHost.value
  if (host) {
    host.addEventListener('pointermove', onPointerMove)
    host.addEventListener('pointerleave', onPointerLeave)
    host.addEventListener('pointerdown', onPointerDown)
    host.addEventListener('pointerup', onPointerUp)
  }
  if (roleContextStore.hasContext) void load()
})

onBeforeUnmount(() => {
  loadAbort?.abort()
  loadAbort = null
  const host = canvasHost.value
  if (host) {
    host.removeEventListener('pointermove', onPointerMove)
    host.removeEventListener('pointerleave', onPointerLeave)
    host.removeEventListener('pointerdown', onPointerDown)
    host.removeEventListener('pointerup', onPointerUp)
  }
  motionQuery?.removeEventListener('change', onMotionChange)
  motionQuery = null
  disposeScene()
})

function onMotionChange(event: MediaQueryListEvent) {
  reducedMotion.value = event.matches
  if (controls) controls.autoRotate = autoRotate.value && !event.matches
  if (event.matches) cancelFly()
}

/**
 * 每帧比对宿主尺寸，变了才重设渲染器。
 * 不用 ResizeObserver：组件挂载那一帧容器可能还是 0 宽（父级 v-if 刚切过来），
 * 而部分 WebView 宿主不会为后续布局补发 observer 回调，画布就会永远停在 1px。
 */
function syncSize() {
  const host = canvasHost.value
  if (!host || !renderer || !camera) return
  const width = host.clientWidth || 1
  const height = host.clientHeight || 1
  if (width === viewportWidth && height === viewportHeight) return
  viewportWidth = width
  viewportHeight = height
  renderer.setSize(width, height)
  camera.aspect = width / height
  camera.updateProjectionMatrix()
}

function layerText(layer: ConstellationLayer): string {
  return {
    event: '事件层',
    episodic: '情节记忆',
    semantic: '语义记忆',
    core_profile: '核心画像',
    procedural: '程序记忆',
    belief: '信念',
    session: '会话'
  }[layer] ?? layer
}

function visualKindText(kind: ConstellationVisualKind): string {
  return { star: '恒星', planet: '行星', dust: '星尘' }[kind] ?? kind
}

function drilldownHint(kind: ConstellationDrilldown): string {
  return {
    evidence: '点击查看支撑证据',
    trace: '点击查看认知溯源',
    none: '点击高亮来源边，无独立证据页'
  }[kind]
}

function percent(value: number): string {
  return `${Math.round((value ?? 0) * 100)}%`
}

function formatDate(value: string): string {
  const date = new Date(value)
  return Number.isNaN(date.getTime())
    ? value
    : formatProjectDateTime(date, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}
</script>

<style scoped>
.constellation {
  position: relative;
  width: 100%;
  height: 100%;
  min-height: 560px;
  border-radius: var(--radius-xl);
  overflow: hidden;
  /*
   * 深色画布区（DESIGN.md §7）：主题 B 是白纸，发光节点直接画在白底上看不见。
   * 深色只限本区域：在这里把文字、边框变量局部改成浅色，
   * 里面的积木（复选框、滑块、按钮）跟着变，不外溢到页面其余部分。
   */
  --color-text-primary: var(--canvas-3d-text);
  --color-text-secondary: var(--canvas-3d-text);
  --color-text-tertiary: var(--canvas-3d-text-muted);
  --color-border: var(--canvas-3d-line);
  --color-primary-cyan: #38bdf8;
  /* B2：次按钮冷银实底本来就够亮；幽灵 / 文字按钮在深底上改用浅色字 */
  --btn-ghost-ink: var(--canvas-3d-text);
  --btn-ghost-hover-bg: rgba(226, 232, 240, 0.12);
  --btn-text-ink: var(--canvas-3d-text);
  /* Tooltip 层级标签在深底上用原亮色（3D 特例，只用于文字） */
  --color-layer-episodic: #22d3ee;
  --color-layer-semantic: #fbbf24;
  --color-layer-core-profile: #a78bfa;
  --color-layer-event: #94a3b8;
  --color-layer-belief: #f472b6;
  --color-layer-procedural: #34d399;
  /* v2「午夜星海」深空底：只在星图组件内局部覆盖 --canvas-3d-bg，其余深色画布 token 不动 */
  background: radial-gradient(ellipse at 50% 45%, #0d1529 0%, #060913 55%, #02040a 100%);
  border: 1px solid var(--card-line);
  color: var(--color-text-primary);
}

.canvas-host {
  position: absolute;
  inset: 0;
}

.canvas-host :deep(canvas.constellation-canvas) {
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
}

.canvas-host :deep(canvas.constellation-canvas:active) {
  cursor: grabbing;
}

/* HUD：深空毛玻璃（blur 14px，在 DESIGN.md 毛玻璃上限 16px 以内） */
.hud {
  position: absolute;
  background: rgba(10, 16, 30, 0.6);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  border: 1px solid rgba(148, 197, 255, 0.15);
  border-radius: var(--radius-lg);
  padding: var(--spacing-md);
  color: var(--color-text-secondary);
  font-size: var(--font-size-small);
  pointer-events: auto;
}

.hud-left {
  top: var(--spacing-lg);
  left: var(--spacing-lg);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  max-width: 320px;
}

.hud-right {
  top: var(--spacing-lg);
  right: var(--spacing-lg);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  min-width: 220px;
}

.hud-stat {
  margin: 0;
  color: var(--color-text-primary);
}

.hud-sep {
  margin: 0 4px;
  color: var(--color-text-tertiary);
}

.hud-note {
  margin: 0;
  color: var(--color-text-tertiary);
}

.hud-note.muted {
  opacity: 0.75;
}

.hud-toggle,
.hud-slider {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-text-secondary);
}

.hud-slider {
  flex-direction: column;
  align-items: stretch;
  gap: var(--spacing-xs);
}

.hud-actions {
  display: flex;
  gap: var(--spacing-sm);
}

.hud-btn {
  flex: 1;
}

.hud-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.hud-hint {
  position: absolute;
  left: var(--spacing-lg);
  bottom: var(--spacing-md);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--canvas-3d-text-muted);
  opacity: 0.7;
  pointer-events: none;
}

/* Tooltip */
.node-tooltip {
  position: absolute;
  z-index: 10;
  max-width: 280px;
  padding: var(--spacing-md);
  background: rgba(8, 13, 26, 0.85);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  border: 1px solid rgba(186, 230, 253, 0.22);
  border-radius: var(--radius-lg);
  pointer-events: none;
}

.tip-ornament {
  display: inline-block;
  margin: 0 0 var(--spacing-xs);
  padding: 2px var(--spacing-sm);
  font-size: var(--font-size-small);
  color: #fcd34d;
  background: rgba(251, 191, 36, 0.16);
  border-radius: var(--radius-full);
}

.tip-label {
  margin: 0 0 var(--spacing-xs);
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-primary);
  line-height: var(--line-height-normal);
}

.tip-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
  margin-bottom: var(--spacing-sm);
}

.tip-tag {
  padding: 1px 6px;
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-full);
}

.tip-tag.dormant {
  color: var(--color-text-tertiary);
}

/* 层级色只用于 Tooltip 文字点缀 */
.tip-tag.layer-event { color: var(--color-layer-event); border-color: var(--color-layer-event); }
.tip-tag.layer-episodic { color: var(--color-layer-episodic); border-color: var(--color-layer-episodic); }
.tip-tag.layer-semantic { color: var(--color-layer-semantic); border-color: var(--color-layer-semantic); }
.tip-tag.layer-core_profile { color: var(--color-layer-core-profile); border-color: var(--color-layer-core-profile); }
.tip-tag.layer-procedural { color: var(--color-layer-procedural); border-color: var(--color-layer-procedural); }
.tip-tag.layer-belief { color: var(--color-layer-belief); border-color: var(--color-layer-belief); }
.tip-tag.layer-session { color: var(--color-layer-event); border-color: var(--color-layer-event); }

.tip-grid {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px var(--spacing-md);
  margin: 0 0 var(--spacing-sm);
  font-size: var(--font-size-small);
}

.tip-grid dt {
  color: var(--color-text-tertiary);
}

.tip-grid dd {
  margin: 0;
  color: var(--color-text-secondary);
}

.tip-hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-primary-cyan);
}

/* 状态覆盖层 */
.overlay-state {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-md);
  padding: var(--spacing-xl);
  color: var(--color-text-secondary);
  background: rgba(6, 9, 19, 0.6);
  border-radius: var(--radius-xl);
}

.overlay-error p {
  margin: 0;
  color: #fca5a5;
}

/*
 * 错误文案可能很长（后端会带 request_id），不限宽会横着铺满整个画布压到 HUD 上。
 * 重试按钮不带 .hud-btn（flex: 1 是给 HUD 里并排按钮用的），
 * 放进这个纵向 flex 容器会被拉成一根竖条。
 */
.overlay-message {
  max-width: 520px;
  text-align: center;
  line-height: var(--line-height-normal);
  overflow-wrap: anywhere;
}

.overlay-retry {
  flex: 0 0 auto;
  min-width: 96px;
}

@media (prefers-reduced-motion: reduce) {
  .node-tooltip {
    transition: none;
  }
}
</style>
