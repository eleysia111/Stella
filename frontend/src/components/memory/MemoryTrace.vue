<template>
  <section class="trace" aria-live="polite">
    <header class="trace-header">
      <h4>溯源</h4>
      <StellaButton variant="text" size="sm" @click="view.closeTrace()">收起</StellaButton>
    </header>

    <p v-if="view.traceLoading" class="trace-state"><StellaSpinner size="sm" /> 正在读取溯源链…</p>
    <div v-else-if="view.traceError" class="trace-state trace-error" role="alert">
      <p>{{ view.traceError }}</p>
      <StellaButton size="sm" @click="retry">重试</StellaButton>
    </div>
    <template v-else-if="view.trace">
      <p class="trace-paths">
        路径：{{ pathLabel(view.trace.path_types) }}
      </p>
      <p class="trace-content">{{ view.trace.memory.content }}</p>

      <div v-if="view.trace.episodes.length" class="trace-block">
        <h5>来源情景</h5>
        <ul>
          <li v-for="episode in view.trace.episodes" :key="episode.id" :title="episode.id">
            <time>{{ formatDate(episode.created_at) }}</time>
            <StellaBadge v-if="episodeStateLabel(episodeText(episode).state)" class="dormant-badge" :text="episodeStateLabel(episodeText(episode).state)!" />
            <StellaBadge v-if="episode.dormant" class="dormant-badge" text="已休眠" />
            <p>{{ episodeText(episode).text }}</p>
          </li>
        </ul>
      </div>

      <div class="trace-block">
        <h5>原始事件（{{ view.trace.events.length }}）</h5>
        <p v-if="!view.trace.events.length" class="trace-state">没有可达的原始事件。</p>
        <ol v-else>
          <li v-for="event in visibleEvents" :key="event.id">
            <time>{{ formatDate(event.occurred_at) }}</time>
            <p>{{ readableContent(event.content) }}</p>
          </li>
        </ol>
        <StellaButton
          v-if="view.trace.events.length > visibleCount"
          variant="text"
          size="sm"
          class="more-events"
          @click="visibleCount += PAGE"
        >
          显示更多事件（剩余 {{ view.trace.events.length - visibleCount }}）
        </StellaButton>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useMemoryViewStore } from '@/stores/memoryView'
import { StellaBadge, StellaButton, StellaSpinner } from '@/components/ui'
import { displayDate, episodeStateLabel, episodeText, readableContent } from '@/utils/memoryPresentation'

const PAGE = 20
const view = useMemoryViewStore()
const visibleCount = ref(PAGE)

const visibleEvents = computed(() => view.trace?.events.slice(0, visibleCount.value) ?? [])
const formatDate = (value: string) => displayDate(value)
const pathLabel = (paths: string[]) => {
  const labels: Record<string, string> = { extraction: '抽取', promotion: '情景晋升' }
  // 不认识的路径不露英文枚举
  return paths.length ? [...new Set(paths.map(path => labels[path] ?? '其他'))].join(' + ') : '未标注'
}
const retry = () => {
  visibleCount.value = PAGE
  if (view.traceId) void view.openTrace(view.traceId)
}
</script>

<style scoped>
.trace {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  margin-top: var(--spacing-lg);
  padding: var(--spacing-lg);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-bg-primary);
}

.trace-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.trace-header h4,
.trace-block h5 {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-primary);
}

.trace-paths,
.trace-state {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.trace-error {
  flex-direction: column;
  align-items: flex-start;
  color: var(--color-error);
}

.trace-error p {
  margin: 0;
}

.trace-content {
  margin: 0;
  line-height: var(--line-height-relaxed);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.trace-block ul,
.trace-block ol {
  list-style: none;
  margin: var(--spacing-sm) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.trace-block li {
  padding-left: var(--spacing-md);
  border-left: 1px solid var(--color-border-light);
}

.trace-block time {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.trace-block p {
  margin: var(--spacing-xs) 0 0;
  line-height: var(--line-height-normal);
  overflow-wrap: anywhere;
}

.dormant-badge {
  margin-left: var(--spacing-sm);
}

.more-events {
  margin-top: var(--spacing-sm);
}

</style>
