<template>
  <div class="timeline">
    <div v-if="loading && !episodes.length" class="timeline-skeleton" aria-live="polite">
      <StellaSkeleton :rows="6" />
      <span class="sr-only">正在加载情景</span>
    </div>

    <div v-else-if="error && !episodes.length" class="timeline-error" role="alert">
      <p>{{ error }}</p>
      <StellaButton size="sm" @click="$emit('retry')">重试</StellaButton>
    </div>

    <div v-else-if="started && !episodes.length" class="timeline-empty">
      <StellaEmpty
        illustration="memory"
        title="当前筛选下没有情景记录"
        description="试试放宽时间范围，或打开「显示已休眠」。"
      />
    </div>

    <template v-else>
      <section v-for="group in groups" :key="group.key" class="month-group" :data-month="group.label">
        <h3 class="month-label">{{ group.label }}</h3>
        <div class="month-body">
          <div v-for="(chunk, index) in group.chunks" :key="`${group.key}-${index}`" class="reading-group">
            <article
              v-for="episode in chunk"
              :key="episode.id"
              class="episode-card"
              :class="{ dormant: episode.dormant }"
              :data-episode-id="episode.id"
              tabindex="0"
              @click="$emit('select', episode, $event)"
              @keydown.enter.prevent="$emit('select', episode, $event)"
              @keydown.space.prevent="$emit('select', episode, $event)"
            >
              <div class="episode-rail" aria-hidden="true"></div>
              <div class="episode-body">
                <div class="episode-meta">
                  <time :datetime="episode.occurred_at">{{ formatDate(episode.occurred_at) }}</time>
                  <StellaBadge v-if="episode.dormant" text="已休眠" />
                  <StellaBadge v-for="origin in memoryOriginLabels(episode.origins)" :key="origin" :text="origin" />
                  <!-- G34 / Q21：没有微故事时显示前两句摘录，标「正在整理」或「摘录」 -->
                  <StellaBadge v-if="episodeStateLabel(episodeText(episode).state)" :text="episodeStateLabel(episodeText(episode).state)!" />
                </div>
                <p class="episode-summary" :class="{ excerpt: episodeText(episode).isExcerpt }">{{ episodeText(episode).text }}</p>
                <div class="episode-footer">
                  <span v-if="episode.entity_ids.length" class="entity-list">
                    <ContactLabel
                      v-for="entityId in episode.entity_ids"
                      :key="entityId"
                      :entity-id="entityId"
                      compact
                      class="entity-chip"
                    />
                  </span>
                  <span class="metric">重要度 {{ percent(episode.importance) }}</span>
                  <span class="metric">证据 {{ episode.evidence_count ?? '—' }}</span>
                  <span class="metric">晋升 {{ episode.promoted_semantic_count ?? '—' }}</span>
                </div>
              </div>
            </article>
          </div>
        </div>
      </section>

      <div class="timeline-footer">
        <p v-if="error" class="footer-error" role="alert">{{ error }}</p>
        <StellaButton
          v-if="hasMore"
          class="load-more"
          :loading="loading"
          @click="$emit('load-more')"
        >
          {{ loading ? '正在加载…' : '加载更多' }}
        </StellaButton>
        <p v-else class="footer-done">已加载全部情景</p>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { StellaBadge, StellaButton, StellaEmpty, StellaSkeleton } from '@/components/ui'
import { computed, onMounted, watch } from 'vue'
import type { Episode } from '@/api/memory'
import { displayDate, episodeStateLabel, episodeText, memoryOriginLabels, monthGroups } from '@/utils/memoryPresentation'
import { useContactDirectoryStore } from '@/stores/contactDirectory'
import ContactLabel from '@/components/common/ContactLabel.vue'

const props = defineProps<{
  episodes: Episode[]
  loading: boolean
  error: string | null
  hasMore: boolean
  started: boolean
}>()

defineEmits<{
  select: [episode: Episode, event: Event]
  'load-more': []
  retry: []
}>()

// 联系人名录只为把 entity_id 显示成人名，加载失败不影响时间轴本身
const directory = useContactDirectoryStore()
onMounted(() => void directory.load())
watch(() => props.episodes.length, () => void directory.load())

// D25 §3.4：情景自带 entities 时并进名录，名字和联系人页同一份；没有就靠上面那次列表读取
watch(() => props.episodes, list => directory.absorb(list.flatMap(item => item.entities ?? [])), { immediate: true })

const groups = computed(() => monthGroups(props.episodes))
const formatDate = (value: string) => displayDate(value)
const percent = (value: number) => `${Math.round((value ?? 0) * 100)}%`
</script>

<style scoped>
.timeline {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xl);
}

.month-group {
  display: grid;
  grid-template-columns: 120px minmax(0, 1fr);
  gap: var(--spacing-lg);
}

/* 月份标签原来直接压在星空背景上，落在亮区时看不清（F12 验收遗留），垫一层实色表面 */
.month-label {
  margin: 0;
  padding: var(--spacing-xs) var(--spacing-md);
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-secondary);
  background: var(--color-bg-secondary);
  border-radius: var(--radius-md);
  position: sticky;
  top: 0;
  align-self: start;
  justify-self: start;
}

.month-body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
  border-left: 1px solid var(--color-border-light);
  padding-left: var(--spacing-lg);
}

.reading-group {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.episode-card {
  position: relative;
  display: flex;
  gap: var(--spacing-md);
  padding: var(--spacing-md) var(--spacing-lg);
  background: var(--glass-bg);
  backdrop-filter: blur(var(--glass-blur));
  -webkit-backdrop-filter: blur(var(--glass-blur));
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-md);
  box-shadow: var(--glass-shadow);
  cursor: pointer;
  transition: border-color var(--transition-fast) var(--easing-ease-out),
    box-shadow var(--transition-fast) var(--easing-ease-out);
}

.episode-card:hover {
  border-color: var(--color-primary-cyan);
  box-shadow: var(--glass-shadow), var(--glow-shadow);
}

.episode-card:focus-visible {
  outline: 2px solid var(--color-primary-cyan);
  outline-offset: 2px;
}

.episode-card.dormant {
  opacity: 0.72;
}

.episode-rail {
  position: absolute;
  left: calc(-1 * var(--spacing-lg) - 1px);
  top: var(--spacing-lg);
  width: var(--spacing-sm);
  height: var(--spacing-sm);
  border-radius: var(--radius-full);
  background: var(--color-primary-cyan);
  transform: translateX(-50%);
}

/* 层级色只给 StellaBadge（DESIGN.md），轨道圆点用强调青；休眠为中性灰 */
.episode-card.dormant .episode-rail {
  background: var(--color-border);
}

.episode-body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  min-width: 0;
  flex: 1;
}

.episode-meta {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.episode-summary {
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-body);
  line-height: var(--line-height-relaxed);
  overflow-wrap: anywhere;
}

/* 摘录用次文字色，和微故事区分开 */
.episode-summary.excerpt {
  color: var(--color-text-secondary);
}

.episode-footer {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-md);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.entity-list {
  display: inline-flex;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
  overflow-wrap: anywhere;
}

/* 头像 + 名字（D25）；只用细描边，不做填充块、不新增渐变 */
.entity-chip {
  padding: 0 var(--spacing-sm) 0 0;
  font-size: var(--font-size-small);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-full);
}

.timeline-footer {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-lg) 0;
}

.load-more {
  min-width: 160px;
}

.footer-done,
.footer-error {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.footer-error {
  color: var(--color-error);
}

/* 静态骨架，不再占用全站唯一的循环动效额度（DESIGN.md 设计约束） */
.timeline-skeleton {
  padding: var(--spacing-lg);
}

.timeline-empty {
  padding: var(--spacing-2xl) 0;
  color: var(--color-text-secondary);
}


@media (max-width: 900px) {
  .month-group {
    grid-template-columns: minmax(0, 1fr);
  }

  .month-label {
    position: static;
  }
}

@media (prefers-reduced-motion: reduce) {
  .episode-card {
    transition: none;
  }
}

</style>
