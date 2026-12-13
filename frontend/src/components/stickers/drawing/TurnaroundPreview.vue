<template>
  <div class="turnaround" :aria-busy="!url && !failed">
    <figure v-for="(view, index) in TURNAROUND_VIEWS" :key="view" class="turnaround__cell">
      <div class="turnaround__frame">
        <StellaSpinner v-if="!url && !failed" size="sm" />
        <span v-else-if="failed" class="turnaround__failed">预览读不出来</span>
        <div v-else class="turnaround__crop" role="img" :aria-label="`三视图${view}`" :style="cropStyle(index)" />
      </div>
      <figcaption class="turnaround__caption">{{ view }}</figcaption>
    </figure>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { StellaSpinner } from '@/components/ui'
import { TURNAROUND_VIEWS } from '@/api/stickerDrawing'
import { createObjectUrlHolder } from '@/utils/blob'

/** 三视图是一张横排正、侧、背的图：按宽度三等分显示（N12 §3） */
const props = defineProps<{ source: string; load: (signal: AbortSignal) => Promise<Blob> }>()

const url = ref('')
const failed = ref(false)
const holder = createObjectUrlHolder()
let controller: AbortController | null = null

const cropStyle = (index: number) => ({
  backgroundImage: `url("${url.value}")`,
  backgroundSize: '300% 100%',
  backgroundPosition: `${index * 50}% 0`
})

async function fetchImage() {
  controller?.abort()
  controller = new AbortController()
  url.value = ''
  failed.value = false
  try {
    url.value = holder.set(await props.load(controller.signal)) ?? ''
  } catch (error) {
    if ((error as Error)?.name === 'AbortError') return
    failed.value = true
  }
}

watch(() => props.source, fetchImage, { immediate: true })

onBeforeUnmount(() => {
  controller?.abort()
  holder.dispose()
})
</script>

<style scoped>
.turnaround {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--spacing-sm);
}

.turnaround__cell {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  margin: 0;
}

.turnaround__frame {
  display: flex;
  align-items: center;
  justify-content: center;
  aspect-ratio: 1;
  overflow: hidden;
  border-radius: var(--radius-md);
  background: var(--color-bg-tertiary);
}

.turnaround__crop {
  width: 100%;
  height: 100%;
  background-repeat: no-repeat;
}

.turnaround__caption,
.turnaround__failed {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  text-align: center;
}
</style>
