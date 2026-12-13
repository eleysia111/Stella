<template>
  <div class="bricks-gallery">
    <header class="bricks-gallery__intro">
      <h1 class="bricks-gallery__title">积木展厅</h1>
      <p class="bricks-gallery__lead">
        仅开发态可见。每行一个积木，按七态平铺；hover 与 focus 请用鼠标和 Tab 键实际触发。
      </p>
    </header>

    <section class="bricks-gallery__group">
      <h2 class="bricks-gallery__group-title">按钮矩阵（G30 对照用）</h2>
      <ButtonMatrix />
    </section>

    <section v-for="group in groups" :key="group.title" class="bricks-gallery__group">
      <h2 class="bricks-gallery__group-title">{{ group.title }}</h2>
      <div class="bricks-gallery__grid" role="table" :aria-label="group.title">
        <div class="bricks-gallery__row bricks-gallery__row--head" role="row">
          <span role="columnheader">积木</span>
          <span v-for="state in STATES" :key="state" role="columnheader">{{ state }}</span>
        </div>
        <div v-for="brick in group.bricks" :key="brick" class="bricks-gallery__row" role="row">
          <span class="bricks-gallery__name" role="rowheader">{{ brick }}</span>
          <div v-for="state in STATES" :key="state" class="bricks-gallery__cell" role="cell">
            <BrickSample v-if="P1_BRICKS.includes(brick)" :brick="brick" :state="state" />
            <BrickSampleP3 v-else :brick="brick" :state="state" />
          </div>
        </div>
      </div>
    </section>

    <section class="bricks-gallery__group">
      <h2 class="bricks-gallery__group-title">反馈服务 feedback</h2>
      <div class="bricks-gallery__actions">
        <StellaButton @click="feedback.success('已保存')">success</StellaButton>
        <StellaButton @click="feedback.info('已同步到最新')">info</StellaButton>
        <StellaButton @click="feedback.warning('配置未保存')">warning</StellaButton>
        <StellaButton @click="feedback.error('请求失败，请重试')">error</StellaButton>
        <StellaButton @click="onConfirm(false)">confirm</StellaButton>
        <StellaButton variant="danger" @click="onConfirm(true)">confirm · danger</StellaButton>
        <StellaButton @click="feedback.notify({ title: '后台任务完成', message: '角色包已校验' })">notify</StellaButton>
      </div>
      <p class="bricks-gallery__hint">最近一次确认结果：{{ confirmResult }}</p>
    </section>

    <section class="bricks-gallery__group">
      <h2 class="bricks-gallery__group-title">图片裁剪 StellaImageCropper</h2>
      <div class="bricks-gallery__actions">
        <StellaButton @click="openCropper('1:1')">裁剪头像 1:1</StellaButton>
        <StellaButton @click="openCropper('3:4')">裁剪立绘 3:4</StellaButton>
      </div>
      <p class="bricks-gallery__hint">最近一次导出：{{ cropResult }}</p>
      <StellaImageCropper
        v-model:visible="cropperOpen"
        src="/art/empty_state_role.webp"
        :aspect="cropAspect"
        :max-bytes="200 * 1024"
        @confirm="onCropped"
      />
    </section>

    <section class="bricks-gallery__group">
      <h2 class="bricks-gallery__group-title">混合场景</h2>
      <StellaGlassCard title="筛选与编辑" padding="lg">
        <div class="bricks-gallery__mixed">
          <StellaSearchInput v-model="mixed.keyword" placeholder="搜索记忆" />
          <StellaDatePicker v-model="mixed.range" type="daterange" />
          <StellaSelect v-model="mixed.layer" :options="LAYER_OPTIONS" placeholder="记忆层级" clearable />
          <StellaInputNumber v-model="mixed.importance" :min="0" :max="1" :step="0.1" :precision="1" />
        </div>
        <StellaTable :data="[]" :columns="MIXED_COLUMNS" empty-text="当前筛选下没有记录" />
        <div class="bricks-gallery__badges">
          <StellaBadge v-for="layer in LAYERS" :key="layer" :layer="layer" :text="layer" />
          <StellaBadge status="success" text="已启用" />
          <StellaBadge status="error" text="校验失败" />
          <StellaBadge text="草稿" />
        </div>
        <p class="bricks-gallery__hint">当前值：{{ JSON.stringify(mixed) }}</p>
        <template #footer>
          <StellaButton variant="ghost" @click="drawerOpen = true">打开抽屉</StellaButton>
          <StellaButton @click="modalOpen = true">打开对话框</StellaButton>
          <StellaButton variant="primary">应用筛选</StellaButton>
        </template>
      </StellaGlassCard>
    </section>

    <StellaModal v-model:visible="modalOpen" title="新增联系人">
      <div class="bricks-gallery__form">
        <StellaInput v-model="mixed.name" placeholder="名称" aria-label="名称" />
        <StellaTextarea v-model="mixed.note" placeholder="备注" :maxlength="200" show-count aria-label="备注" />
        <StellaDatePicker v-model="mixed.date" aria-label="认识日期" />
        <StellaSelect v-model="mixed.layer" :options="LAYER_OPTIONS" aria-label="层级" />
      </div>
      <template #footer>
        <StellaButton variant="ghost" @click="modalOpen = false">取消</StellaButton>
        <StellaButton variant="primary" @click="modalOpen = false">保存</StellaButton>
      </template>
    </StellaModal>

    <StellaDrawer v-model:visible="drawerOpen" title="情景详情">
      <StellaEmpty title="暂无溯源记录" description="这条情景还没有关联原始事件。" size="sm" />
      <template #footer>
        <StellaButton @click="drawerOpen = false">关闭</StellaButton>
      </template>
    </StellaDrawer>
  </div>
</template>

<script setup lang="ts">
import ButtonMatrix from './ButtonMatrix.vue'
import { reactive, ref } from 'vue'
import {
  StellaBadge,
  StellaButton,
  StellaDatePicker,
  StellaDrawer,
  StellaEmpty,
  StellaGlassCard,
  StellaImageCropper,
  StellaInput,
  StellaInputNumber,
  StellaModal,
  StellaSearchInput,
  StellaSelect,
  StellaTable,
  StellaTextarea,
  feedback,
  type StellaLayer
} from '@/components/ui'
import BrickSample from './BrickSample.vue'
import BrickSampleP3 from './BrickSampleP3.vue'
import { BRICK_GROUPS, P1_BRICKS, STATES } from './bricksCatalog'

const groups = BRICK_GROUPS
const LAYERS: StellaLayer[] = ['episodic', 'semantic', 'core_profile', 'event', 'belief', 'procedural']
const LAYER_OPTIONS = LAYERS.map(layer => ({ label: layer, value: layer }))

const modalOpen = ref(false)
const drawerOpen = ref(false)
const confirmResult = ref('无')
const cropperOpen = ref(false)
const cropAspect = ref<'1:1' | '3:4'>('1:1')
const cropResult = ref('无')
const MIXED_COLUMNS = [
  { prop: 'title', label: '情景' },
  { prop: 'layer', label: '层级', width: 120 }
]

function openCropper(aspect: '1:1' | '3:4') {
  cropAspect.value = aspect
  cropperOpen.value = true
}

function onCropped(blob: Blob) {
  cropResult.value = `${blob.type}，${Math.round(blob.size / 1024)} KB`
}

const mixed = reactive({
  keyword: '',
  range: null as [string, string] | null,
  layer: undefined as string | undefined,
  importance: 0.5 as number | null,
  name: '',
  note: '',
  date: undefined as string | undefined
})

async function onConfirm(danger: boolean) {
  const ok = await feedback.confirm({
    title: danger ? '删除这条记忆？' : '保存修改？',
    message: danger ? '删除后无法恢复，相关溯源也会断开。' : '修改会立即写入当前角色的记忆库。',
    danger
  })
  confirmResult.value = ok ? '确认' : '取消'
}
</script>

<style scoped>
.bricks-gallery {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-2xl);
  padding: var(--spacing-xl);
}

.bricks-gallery__intro {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.bricks-gallery__title {
  margin: 0;
  font-size: var(--font-size-h3);
}

.bricks-gallery__lead,
.bricks-gallery__hint {
  margin: 0;
  color: var(--color-text-tertiary);
}

.bricks-gallery__group {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.bricks-gallery__group-title {
  margin: 0;
  font-size: var(--font-size-title);
}

.bricks-gallery__grid {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  overflow-x: auto;
}

.bricks-gallery__row {
  display: grid;
  grid-template-columns: 160px repeat(7, minmax(180px, 1fr));
  gap: var(--spacing-md);
  align-items: center;
  padding: var(--spacing-sm) 0;
  border-bottom: 1px solid var(--color-border-light);
}

.bricks-gallery__row--head {
  color: var(--color-text-tertiary);
  font-size: var(--font-size-small);
}

.bricks-gallery__name {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.bricks-gallery__cell {
  min-width: 0;
}

.bricks-gallery__actions,
.bricks-gallery__badges {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-sm);
}

.bricks-gallery__mixed {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--spacing-md);
}

.bricks-gallery__form {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}
</style>
