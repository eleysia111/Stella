<template>
  <div class="sticker-studio">
    <div class="sticker-studio__bar">
      <StellaSegmented v-model="view" :options="VIEWS" size="sm" ariaLabel="表情包" />
      <span class="sticker-studio__providers">生图：{{ imageName }} · 看图：{{ chatName }}</span>
    </div>

    <StickerLibrary v-show="view === 'wall'" ref="libraryRef" :role-id="roleId" :role-name="roleName" />

    <!-- v-if：没打开「画表情包」时不去读形象卡和画图设置 -->
    <div v-if="view === 'draw'" class="sticker-studio__draw">
      <div ref="styleAnchor">
        <StickerStyleCard :role-id="roleId" :role-name="roleName" :chat-name="chatName" :image-name="imageName" @status="value => (styleStatus = value.status)" />
      </div>
      <StellaInlineError v-if="drawingError" :error="drawingError" :retry="loadDrawing" />
      <StickerDrawPanel
        :role-id="roleId"
        :role-name="roleName"
        :image-name="imageName"
        :unavailable="drawingState?.unavailable_reason ?? null"
        @saved="onDrawn"
        @open-style="scrollToStyle"
      />
      <CompanionDrawingCard
        :role-id="roleId"
        :role-name="roleName"
        :state="drawingState"
        @updated="value => (drawingState = value)"
        @open-style="scrollToStyle"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { StellaInlineError, StellaSegmented } from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import { stickerDrawingService, type CompanionDrawing, type StickerStyleStatus } from '@/api/stickerDrawing'
import { useProvidersStore } from '@/stores/providers'
import StickerLibrary from './StickerLibrary.vue'
import CompanionDrawingCard from './drawing/CompanionDrawingCard.vue'
import StickerDrawPanel from './drawing/StickerDrawPanel.vue'
import StickerStyleCard from './drawing/StickerStyleCard.vue'

/**
 * 角色工坊「表情包」Tab（G17 表情墙 + v1.1.4 G19 画表情包）。表情、形象卡、画图设置都属于这个角色（N12 按角色分开），
 * 在哪个角色的工坊里画，就是哪个角色的。顶部写明会用到的生图和看图供应商。
 */
const props = defineProps<{ roleId: string; roleName: string }>()

const VIEWS = [
  { value: 'wall', label: '表情墙' },
  { value: 'draw', label: '画表情包' }
]

const view = ref<'wall' | 'draw'>('wall')
const styleStatus = ref<StickerStyleStatus | null>(null)
const libraryRef = ref<InstanceType<typeof StickerLibrary> | null>(null)
const styleAnchor = ref<HTMLElement | null>(null)
/** 伴侣现画设置：available / unavailable_reason 同时决定「画一张」能不能用（N12 §5） */
const drawingState = ref<CompanionDrawing | null>(null)
const drawingError = ref<RequestFailure | null>(null)

async function loadDrawing() {
  try {
    drawingState.value = await stickerDrawingService.getDrawing(props.roleId)
    drawingError.value = null
  } catch (error) {
    drawingError.value = requestFailure(error)
  }
}

function scrollToStyle() {
  styleAnchor.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

function onDrawn() {
  void libraryRef.value?.reload()
}
const providers = useProvidersStore()

const imageName = computed(() => providers.activeImage?.name ?? (providers.loaded ? '没有' : '…'))
const chatName = computed(() => providers.active?.name ?? (providers.loaded ? '没有' : '…'))

// 画完入库后回到表情墙能看到新表情
watch(view, value => {
  if (value === 'wall') void libraryRef.value?.reload()
})
watch(() => props.roleId, () => {
  styleStatus.value = null
  drawingState.value = null
})

// 打开「画表情包」、形象卡状态变了（确认 / 删参考图）时重新读可用性
watch([view, styleStatus], ([value]) => {
  if (value === 'draw') void loadDrawing()
})

onMounted(() => {
  if (!providers.loaded) void providers.load()
})

defineExpose({ reloadWall: () => libraryRef.value?.reload() })
</script>

<style scoped>
.sticker-studio {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.sticker-studio__bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.sticker-studio__providers {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.sticker-studio__draw {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}
</style>
