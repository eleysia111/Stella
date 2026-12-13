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
        <StellaButton size="sm" class="hud-btn" @click="resetView">重置视角</StellaButton>
        <StellaButton size="sm" class="hud-btn" @click="focusCenter">居中聚焦</StellaButton>
      </div>
    </div>

    <!-- 悬浮毛玻璃卡片 -->
    <div
      v-if="hovered"
      class="node-tooltip"
      :style="{ left: `${tooltip.x}px`, top: `${tooltip.y}px` }"
      role="tooltip"
    >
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
import { ref, reactive, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import {
  getConstellation,
  type ConstellationData,
  type ConstellationNode,
  type ConstellationEdge,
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

const hovered = ref<ConstellationNode | null>(null)
const tooltip = reactive({ x: 0, y: 0 })

let loadAbort: AbortController | null = null

// ---- 3D 资源（非响应式） ----
let renderer: THREE.WebGLRenderer | null = null
let scene: THREE.Scene | null = null
let camera: THREE.PerspectiveCamera | null = null
let controls: OrbitControls | null = null
let animationId: number | null = null
let clock: THREE.Clock | null = null
let glowTexture: THREE.Texture | null = null
const disposables: { dispose: () => void }[] = []
let nodeMeshes: THREE.Object3D[] = []
/** 每组边：geometry 顶点顺序与 edges 下标严格一一对应，高亮时按组内下标改色 */
interface EdgeGroup {
  kind: EdgeKind
  edges: ConstellationEdge[]
  lines: THREE.LineSegments
}
let edgeGroups: EdgeGroup[] = []
/** node id -> 关联边 id 集合，悬浮时判定“直系来源边” */
let edgeAdjacency = new Map<string, Set<string>>()
let dustPoints: THREE.Points | null = null
let dustNodes: ConstellationNode[] = []
/** 上一帧同步过的宿主尺寸，syncSize() 据此判断是否需要重设渲染器 */
let viewportWidth = 0
let viewportHeight = 0
let reducedMotion = false
let motionQuery: MediaQueryList | null = null

const raycaster = new THREE.Raycaster()
// 默认阈值 1 在 [-1,1] 的归一化球壳里等于「整屏命中」，必须收紧到接近点云视觉半径
raycaster.params.Points.threshold = 0.012
const pointer = new THREE.Vector2()
let pointerInside = false

// 星宿光度谱（DESIGN.md 3D 专色板）
const STAR_GOLD = new THREE.Color('#F59E0B')
const STAR_PURPLE = new THREE.Color('#8B5CF6')
const PLANET_CYAN = new THREE.Color('#06B6D4')
const PLANET_SKY = new THREE.Color('#38BDF8')
const DUST_SILVER = new THREE.Color('#E2E8F0')
const DORMANT_GREY = new THREE.Color('#475569')

/** 几何量化：世界单位半径，Sprite 光晕为半径的 6 倍，行星大气描边 1.15× */
const STAR_RADIUS = 0.03
const PLANET_RADIUS = 0.016
const GLOW_SCALE = 6
const ATMOSPHERE_SCALE = 1.15
/** 行星多到这个数以上就不画大气描边，否则叠成一团光斑 */
const ATMOSPHERE_MAX_PLANETS = 24

const EDGE_COLORS: Record<EdgeKind, THREE.Color> = {
  consolidation: new THREE.Color('#06B6D4'),
  promotion: new THREE.Color('#8B5CF6'),
  extraction: new THREE.Color('#94A3B8')
}
/** 静息态有效亮度：DESIGN.md「consolidation 青 α0.35、extraction 灰 α0.18」 */
const EDGE_BASE_ALPHA: Record<EdgeKind, number> = {
  consolidation: 0.35,
  promotion: 0.6,
  extraction: 0.18
}
// promotion 为紫→金渐变，其余两类两端同色
const EDGE_GRADIENT_END: Partial<Record<EdgeKind, THREE.Color>> = {
  promotion: new THREE.Color('#F59E0B')
}
/** 悬浮时：关联边提到 α0.9，其余按 ×0.25 淡出 */
const EDGE_HOVER_ALPHA = 0.9
const EDGE_MUTE_FACTOR = 0.25

/**
 * 边的密度衰减系数。
 *
 * DESIGN.md 的 α 值（consolidation 0.35 等）是按十几条边的稀疏场景定的；
 * 真实 scope 一次能回 150+ 条，其中 consolidation 占七成以上，
 * 同样的 α 叠加后会织成一片亮青把三层球壳整个盖住。
 * 这里按边数线性压到最低 0.3 倍，稀疏时保持原值不变，密集时让结构重新露出来。
 * 悬浮高亮不受影响——那是局部的几条边，仍按 0.9 提亮。
 */
const EDGE_DENSITY_FLOOR = 0.3
const EDGE_DENSITY_FROM = 40
const EDGE_DENSITY_TO = 160

function edgeDensityScale(edgeCount: number): number {
  if (edgeCount <= EDGE_DENSITY_FROM) return 1
  if (edgeCount >= EDGE_DENSITY_TO) return EDGE_DENSITY_FLOOR
  const t = (edgeCount - EDGE_DENSITY_FROM) / (EDGE_DENSITY_TO - EDGE_DENSITY_FROM)
  return 1 - t * (1 - EDGE_DENSITY_FLOOR)
}

/** 当前场景的边密度系数，buildScene 时按实际边数算一次 */
let edgeAlphaScale = 1

/**
 * 一条边两个顶点的 RGB。
 * LineBasicMaterial 的顶点色没有 alpha 通道，透明度只能折进 RGB 亮度里，
 * 所以这里统一用「颜色 × alpha」表达边的强弱，材质本身保持 opacity 1。
 */
function edgeVertexColors(kind: EdgeKind, alpha: number): [number, number, number, number, number, number] {
  const from = EDGE_COLORS[kind]
  const to = EDGE_GRADIENT_END[kind] ?? from
  return [
    Math.min(1, from.r * alpha),
    Math.min(1, from.g * alpha),
    Math.min(1, from.b * alpha),
    Math.min(1, to.r * alpha),
    Math.min(1, to.g * alpha),
    Math.min(1, to.b * alpha)
  ]
}

function stablePick(id: string): boolean {
  let sum = 0
  for (let i = 0; i < id.length; i++) sum = (sum + id.charCodeAt(i)) % 997
  return sum % 2 === 0
}

function nodeColor(node: ConstellationNode): THREE.Color {
  if (node.dormant) return DORMANT_GREY.clone()
  if (node.visual_kind === 'star') return (stablePick(node.id) ? STAR_GOLD : STAR_PURPLE).clone()
  if (node.visual_kind === 'planet') return (stablePick(node.id) ? PLANET_CYAN : PLANET_SKY).clone()
  return DUST_SILVER.clone()
}

function createGlowTexture(): THREE.Texture {
  const size = 128
  const canvas = document.createElement('canvas')
  canvas.width = size
  canvas.height = size
  const ctx = canvas.getContext('2d')
  if (ctx) {
    const gradient = ctx.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2)
    gradient.addColorStop(0, 'rgba(255,255,255,1)')
    gradient.addColorStop(0.35, 'rgba(255,255,255,0.45)')
    gradient.addColorStop(1, 'rgba(255,255,255,0)')
    ctx.fillStyle = gradient
    ctx.fillRect(0, 0, size, size)
  }
  const texture = new THREE.CanvasTexture(canvas)
  texture.needsUpdate = true
  return texture
}

function track<T extends { dispose: () => void }>(resource: T): T {
  disposables.push(resource)
  return resource
}

function disposeScene() {
  if (animationId !== null) {
    cancelAnimationFrame(animationId)
    animationId = null
  }
  controls?.dispose()
  controls = null
  // 场景已销毁，Tooltip 指向的节点不再存在
  hovered.value = null

  for (const item of nodeMeshes) {
    scene?.remove(item)
  }
  nodeMeshes = []
  dustPoints = null
  dustNodes = []

  for (const group of edgeGroups) {
    scene?.remove(group.lines)
  }
  edgeGroups = []
  edgeAdjacency = new Map()
  edgeAlphaScale = 1

  // geometry / material / texture 统一走 track() 登记，这里一次性释放
  for (const resource of disposables.splice(0)) resource.dispose()
  glowTexture = null
  clock = null

  if (renderer) {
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

function buildScene(payload: ConstellationData) {
  disposeScene()
  const host = canvasHost.value
  if (!host) return

  scene = new THREE.Scene()
  const width = host.clientWidth || 1
  const height = host.clientHeight || 1
  viewportWidth = width
  viewportHeight = height

  camera = new THREE.PerspectiveCamera(48, width / height, 0.1, 100)
  camera.position.set(1.0, 0.8, 2.2)

  renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true })
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
  renderer.setSize(width, height)
  renderer.setClearColor(0x000000, 0)
  renderer.domElement.classList.add('constellation-canvas')
  host.appendChild(renderer.domElement)

  controls = new OrbitControls(camera, renderer.domElement)
  controls.enableDamping = true
  controls.dampingFactor = 0.08
  controls.minDistance = 1.6
  controls.maxDistance = 3.4
  controls.enablePan = false
  controls.rotateSpeed = 0.6

  glowTexture = track(createGlowTexture())

  // 几何量化来自 DESIGN.md「3D 记忆星图独立特例与专色板」
  const sphereStar = track(new THREE.SphereGeometry(STAR_RADIUS, 20, 20))
  const spherePlanet = track(new THREE.SphereGeometry(PLANET_RADIUS, 16, 16))

  const dustPositions: number[] = []
  const dustColors: number[] = []
  const nodeById = new Map<string, ConstellationNode>()
  const planetCount = payload.nodes.filter(node => node.visual_kind === 'planet').length
  const dustCount = payload.nodes.filter(node => node.visual_kind === 'dust').length

  for (const node of payload.nodes) {
    nodeById.set(node.id, node)
    const color = nodeColor(node)

    if (node.visual_kind === 'dust') {
      dustPositions.push(node.x, node.y, node.z)
      dustColors.push(color.r, color.g, color.b)
      dustNodes.push(node)
      continue
    }

    const radius = node.visual_kind === 'star' ? STAR_RADIUS : PLANET_RADIUS
    const geometry = node.visual_kind === 'star' ? sphereStar : spherePlanet
    const material = track(
      new THREE.MeshBasicMaterial({
        color,
        transparent: true,
        opacity: node.dormant ? 0.55 : 0.95
      })
    )
    const mesh = new THREE.Mesh(geometry, material)
    mesh.position.set(node.x, node.y, node.z)
    mesh.userData.node = node
    mesh.userData.baseScale = 1
    scene.add(mesh)
    nodeMeshes.push(mesh)

    // 光晕：休眠节点按专色板「不再发光」，活跃节点直接按 B4 的 glow_weight 渲染
    // （契约里已对休眠乘过 0.35，前端不再二次衰减）
    if (!node.dormant) {
      const spriteMaterial = track(
        new THREE.SpriteMaterial({
          map: glowTexture,
          color,
          transparent: true,
          opacity: Math.min(0.9, 0.25 + node.glow_weight * 0.65),
          blending: THREE.AdditiveBlending,
          depthWrite: false
        })
      )
      const sprite = new THREE.Sprite(spriteMaterial)
      sprite.scale.setScalar(radius * GLOW_SCALE)
      sprite.position.copy(mesh.position)
      sprite.userData.node = node
      sprite.userData.isGlow = true
      scene.add(sprite)
      nodeMeshes.push(sprite)
    }

    // 行星大气描边：1.15× 背面球壳，各个视角都成环，不随相机朝向翻面。
    // 密集场景下几十个描边会叠成一团青色光斑，反而糊掉行星本体，所以只在稀疏时画。
    if (node.visual_kind === 'planet' && !node.dormant && planetCount <= ATMOSPHERE_MAX_PLANETS) {
      const shellMaterial = track(
        new THREE.MeshBasicMaterial({
          color: PLANET_CYAN,
          transparent: true,
          opacity: 0.35,
          side: THREE.BackSide,
          depthWrite: false
        })
      )
      const shell = new THREE.Mesh(spherePlanet, shellMaterial)
      shell.position.copy(mesh.position)
      shell.scale.setScalar(ATMOSPHERE_SCALE)
      shell.userData.node = node
      shell.userData.isRing = true
      shell.userData.baseScale = ATMOSPHERE_SCALE
      scene.add(shell)
      nodeMeshes.push(shell)
    }
  }

  if (dustPositions.length) {
    const dustGeometry = track(new THREE.BufferGeometry())
    dustGeometry.setAttribute('position', new THREE.Float32BufferAttribute(dustPositions, 3))
    dustGeometry.setAttribute('color', new THREE.Float32BufferAttribute(dustColors, 3))
    const dustMaterial = track(
      new THREE.PointsMaterial({
        // 2.5px 散布点云：关掉距离衰减，保证远近一致的像素尺寸
        size: 2.5,
        sizeAttenuation: false,
        vertexColors: true,
        transparent: true,
        // 上百颗星尘按 0.85 画会和连线糊成噪点，盖住内层恒星；密集时压到 0.45
        opacity: dustCount > 60 ? 0.45 : 0.85,
        depthWrite: false
      })
    )
    const points = new THREE.Points(dustGeometry, dustMaterial)
    scene.add(points)
    nodeMeshes.push(points)
    dustPoints = points
  }

  buildEdges(payload, nodeById)

  clock = new THREE.Clock()
  animate()
}

function buildEdges(payload: ConstellationData, nodeById: Map<string, ConstellationNode>) {
  if (!scene) return

  // 按 kind 分组各建一条 LineSegments：同组内 edges[i] 对应顶点区间 [i*6, i*6+6)
  const grouped = new Map<EdgeKind, ConstellationEdge[]>()
  for (const edge of payload.edges) {
    // 端点被 limit 截掉的边不渲染，否则会指向场景里不存在的坐标
    if (!nodeById.has(edge.source) || !nodeById.has(edge.target)) continue
    const list = grouped.get(edge.kind) ?? []
    list.push(edge)
    grouped.set(edge.kind, list)

    for (const key of [edge.source, edge.target]) {
      const ids = edgeAdjacency.get(key) ?? new Set<string>()
      ids.add(edge.id)
      edgeAdjacency.set(key, ids)
    }
  }

  // 按真正入场的边数（已剔除悬空边）决定静息亮度
  edgeAlphaScale = edgeDensityScale([...grouped.values()].reduce((sum, list) => sum + list.length, 0))

  const orderedKinds: EdgeKind[] = ['extraction', 'consolidation', 'promotion']
  for (const kind of orderedKinds) {
    const edges = grouped.get(kind)
    if (!edges?.length) continue

    const positions: number[] = []
    const colors: number[] = []
    for (const edge of edges) {
      const source = nodeById.get(edge.source)!
      const target = nodeById.get(edge.target)!
      positions.push(source.x, source.y, source.z, target.x, target.y, target.z)
      colors.push(...edgeVertexColors(kind, EDGE_BASE_ALPHA[kind] * edgeAlphaScale))
    }

    const geometry = track(new THREE.BufferGeometry())
    geometry.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3))
    geometry.setAttribute('color', new THREE.Float32BufferAttribute(colors, 3))
    const material = track(
      new THREE.LineBasicMaterial({
        vertexColors: true,
        transparent: true,
        depthWrite: false
      })
    )
    const lines = new THREE.LineSegments(geometry, material)
    scene.add(lines)
    edgeGroups.push({ kind, edges, lines })
  }
}

function animate() {
  animationId = requestAnimationFrame(animate)
  syncSize()
  const delta = clock?.getDelta() ?? 0
  if (!reducedMotion && scene) scene.rotation.y += 0.02 * delta
  controls?.update()
  updateHover()
  renderer?.render(scene as THREE.Scene, camera as THREE.PerspectiveCamera)
}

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
  if (!pointerInside || !scene || !camera) {
    if (hovered.value) setHovered(null)
    return
  }
  raycaster.setFromCamera(pointer, camera)
  // 光晕 Sprite 与大气描边不参与拾取，否则会挡住本体命中判定
  const targets = nodeMeshes.filter(item => !item.userData.isGlow && !item.userData.isRing)
  const hits = raycaster.intersectObjects(targets, false)

  let node: ConstellationNode | null = null
  for (const hit of hits) {
    if (hit.object === dustPoints) {
      // Points 命中只给 index，需要回查对应的 dust 节点
      node = hit.index !== undefined ? dustNodes[hit.index] ?? null : null
    } else {
      node = (hit.object.userData.node as ConstellationNode | undefined) ?? null
    }
    if (node) break
  }

  if (node?.id !== hovered.value?.id) setHovered(node)
}

function setHovered(node: ConstellationNode | null) {
  if (hovered.value?.id === node?.id) return
  hovered.value = node

  for (const item of nodeMeshes) {
    const target = item.userData.node as ConstellationNode | undefined
    if (!target || item.userData.isGlow) continue
    const base = (item.userData.baseScale as number | undefined) ?? 1
    item.scale.setScalar(target.id === node?.id ? base * 1.2 : base)
  }

  applyEdgeHighlight(node?.id ?? null)
}

/**
 * 悬浮节点时把它的直系来源边提亮到 α0.9，其余边乘 0.25 淡出；
 * 无悬浮时全部回到各自的静息亮度。
 */
function applyEdgeHighlight(nodeId: string | null) {
  const related = nodeId === null ? null : edgeAdjacency.get(nodeId) ?? new Set<string>()

  for (const group of edgeGroups) {
    const colorAttr = group.lines.geometry.getAttribute('color') as THREE.BufferAttribute
    const array = colorAttr.array as Float32Array
    const base = EDGE_BASE_ALPHA[group.kind] * edgeAlphaScale

    group.edges.forEach((edge, index) => {
      const alpha = related === null
        ? base
        : related.has(edge.id)
          ? EDGE_HOVER_ALPHA
          : base * EDGE_MUTE_FACTOR
      array.set(edgeVertexColors(group.kind, alpha), index * 6)
    })

    colorAttr.needsUpdate = true
  }
}

function resetView() {
  if (!camera || !controls) return
  camera.position.set(1.0, 0.8, 2.2)
  controls.target.set(0, 0, 0)
  controls.update()
}

/** 保持当前观察方向，把目标拉回原点并贴到最近距离，用于“看丢了”之后快速回到星核 */
function focusCenter() {
  if (!camera || !controls) return
  const direction = camera.position.clone().normalize()
  camera.position.copy(direction.multiplyScalar(controls.minDistance))
  controls.target.set(0, 0, 0)
  controls.update()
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

// ---- 交互：点击下钻 ----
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
  if (!hovered.value) return
  emit('drilldown', hovered.value)
}

watch(() => roleContextStore.context, reload, { flush: 'sync' })

onMounted(() => {
  motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
  reducedMotion = motionQuery.matches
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
  reducedMotion = event.matches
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
   * 深色画布区（DESIGN.md §7）：主题 B 是白纸，发光节点直接画在白底上看不见，
   * 这里给一块 brand-navy 画布。深色只限本区域：在这里把文字、边框变量局部改成浅色，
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
  background: var(--canvas-3d-bg);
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

/* HUD */
.hud {
  position: absolute;
  background: var(--canvas-3d-surface);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--canvas-3d-line);
  border-radius: var(--radius-md);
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

/* Tooltip：继承全局毛玻璃 token */
.node-tooltip {
  position: absolute;
  z-index: 10;
  max-width: 280px;
  padding: var(--spacing-md);
  background: var(--canvas-3d-surface);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--canvas-3d-line);
  border-radius: var(--radius-md);
  pointer-events: none;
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
  background: rgba(10, 21, 48, 0.55);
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
