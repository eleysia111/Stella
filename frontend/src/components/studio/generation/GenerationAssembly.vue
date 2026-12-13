<template>
  <StellaGlassCard padding="lg" class="generation-assembly">
    <template #header>
      <div class="generation-assembly__head">
        <div>
          <h2 class="generation-assembly__title">11 组装与校验</h2>
          <p class="generation-assembly__hint">按角色设定组装人设与世界文件，进行结构校验和加载检查。全部通过后才能保存为角色。</p>
        </div>
        <StellaButton :loading="working === 'assemble'" :disabled="Boolean(working) || !session.can_assemble" @click="assemble">
          {{ preview ? '重新组装' : '组装预览' }}
        </StellaButton>
      </div>
    </template>

    <div class="generation-assembly__body">
      <div class="generation-assembly__assets">
        <AssetSlot :role-id="roleId" :role-name="roleName" type="avatar" label="头像" required />
        <AssetSlot :role-id="roleId" :role-name="roleName" type="illustration" label="立绘" />
      </div>

      <StellaAlert
        v-if="!session.can_assemble"
        type="warning"
        title="有步骤需要复核"
        description="前面改过的步骤会让依赖它的步骤标成「需复核」。逐个重新生成或确认保持原样后才能组装。"
      >
        <template #actions>
          <StellaButton v-for="item in staleSteps" :key="item.step" size="sm" @click="emit('goto', item.step)">{{ item.index }} {{ item.title }}</StellaButton>
        </template>
      </StellaAlert>

      <StellaAlert v-if="failure" type="error" :title="failure.message" :description="failure.hint" />
      <ul v-if="issues.length" class="generation-assembly__issues" aria-label="校验问题">
        <li v-for="(item, index) in issues" :key="index" class="generation-assembly__issue">
          <StellaStatusLight status="error" :label="item.message" />
          <code v-if="item.file || item.field !== '$'">{{ item.file ?? '' }} {{ item.field !== '$' ? item.field : '' }}</code>
          <StellaButton v-if="stepIndex(item.step)" variant="text" size="sm" @click="emit('goto', item.step)">回到第 {{ stepIndex(item.step) }} 步修改</StellaButton>
        </li>
      </ul>

      <template v-if="preview">
        <ul class="generation-assembly__checks" aria-label="校验结果">
          <li><StellaStatusLight status="ok" label="结构校验与交叉引用通过" /></li>
          <li v-for="(value, day) in preview.smoke" :key="day">
            <StellaStatusLight status="ok" :label="`真实加载与日程烟测：${SMOKE_LABELS[day] ?? day}`" />
            <span v-if="typeof value === 'string' && value !== 'ok'" class="generation-assembly__muted">{{ value }}</span>
          </li>
        </ul>
        <StellaAlert
          v-if="preview.defaults_used.length"
          type="info"
          title="这些步骤是空的，会用中性默认值"
          :description="preview.defaults_used.map(name => titles[name] ?? name).join('、')"
        />
        <StellaAlert v-for="(text, index) in preview.warnings" :key="`w${index}`" type="warning" :title="text" />
        <StellaAlert
          v-if="preview.pending_confirmations.length"
          type="info"
          title="还没定的事"
          :description="preview.pending_confirmations.join('；')"
        />
        <StellaCollapse v-model="openFiles" :items="fileItems">
          <template v-for="item in fileItems" #[item.name] :key="item.name">
            <StellaCodeBlock :code="preview.files[item.name]" language="yaml" max-height="320px" :aria-label="item.name" />
          </template>
        </StellaCollapse>
      </template>
      <StellaEmpty v-else-if="session.can_assemble && !failure" size="sm" title="还没有组装" description="点「组装预览」看看会写入哪些文件。组装不调用模型，也不会改动角色。" />
    </div>

    <template #footer>
      <div class="generation-assembly__footer">
        <span class="generation-assembly__muted">保存后会同时生成笔记本作为可读视图，以后的修改在角色工坊里做。不会自动启用。</span>
        <StellaButton variant="primary" :loading="working === 'apply'" :disabled="!preview || Boolean(working)" @click="apply">保存为角色</StellaButton>
      </div>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaCodeBlock,
  StellaCollapse,
  StellaEmpty,
  StellaGlassCard,
  StellaStatusLight,
  type StellaCollapseItem
} from '@/components/ui'
import { requestFailure, type RequestFailure } from '@/api/response'
import {
  generationIssuesOf,
  newOperationId,
  roleGenerationService,
  type AssemblyPreview,
  type GenerationApplyResult,
  type GenerationIssue,
  type GenerationSession
} from '@/api/roleGeneration'
import AssetSlot from '../AssetSlot.vue'

/**
 * 第十步（B5 §8）：组装预览不调用模型、saved:false；「保存为角色」按预览版本写包，202 时由 service 重发。
 * 写包不转正、不启用（runtime_applied:false），转正由父组件按草稿状态决定。会话一变，旧预览作废。
 */
const props = defineProps<{ roleId: string; roleName: string; session: GenerationSession; titles: Record<string, string> }>()
const emit = defineEmits<{ goto: [step: string]; applied: [result: GenerationApplyResult] }>()

const SMOKE_LABELS: Record<string, string> = { weekday: '工作日', weekend: '周末', special: '节日或特殊时期' }

const working = ref<'' | 'assemble' | 'apply'>('')
const preview = ref<AssemblyPreview | null>(null)
const failure = ref<RequestFailure | null>(null)
const issues = ref<GenerationIssue[]>([])
const openFiles = ref<string[]>([])

const staleSteps = computed(() => props.session.steps.filter(item => item.status === 'stale'))
const fileItems = computed<StellaCollapseItem[]>(() => Object.keys(preview.value?.files ?? {}).map(name => ({ name, title: name })))
const stepIndex = (name: string) => props.session.steps.find(item => item.step === name)?.index ?? null

watch(() => props.session.revision, () => {
  preview.value = null
})

function fail(error: unknown) {
  failure.value = requestFailure(error)
  issues.value = generationIssuesOf(failure.value.details)
}

async function assemble() {
  working.value = 'assemble'
  failure.value = null
  issues.value = []
  try {
    preview.value = await roleGenerationService.assemble(props.roleId)
  } catch (error) {
    preview.value = null
    fail(error)
  } finally {
    working.value = ''
  }
}

async function apply() {
  if (!preview.value) return
  working.value = 'apply'
  failure.value = null
  issues.value = []
  try {
    // 网络中断时由用户再点一次：同一份预览会用新 operation 重做，服务端按预览版本校验
    const result = await roleGenerationService.apply(props.roleId, { operation_id: newOperationId(), preview_revision: preview.value.preview_revision })
    emit('applied', result)
  } catch (error) {
    fail(error)
  } finally {
    working.value = ''
  }
}
</script>

<style scoped>
.generation-assembly__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
  width: 100%;
}

.generation-assembly__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.generation-assembly__hint,
.generation-assembly__muted {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.generation-assembly__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.generation-assembly__assets {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-md);
}

.generation-assembly__issues,
.generation-assembly__checks {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin: 0;
  padding: 0;
  list-style: none;
}

.generation-assembly__issue {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.generation-assembly__footer {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  width: 100%;
}

.generation-assembly__footer > span {
  flex: 1;
}
</style>
