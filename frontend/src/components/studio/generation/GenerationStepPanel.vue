<template>
  <StellaGlassCard padding="lg" class="generation-step">
    <template #header>
      <div class="generation-step__head">
        <div>
          <h2 class="generation-step__title">{{ step.index }} {{ step.title }}</h2>
          <p class="generation-step__hint">{{ STEP_HINTS[step.step] }}</p>
        </div>
        <StellaBadge v-if="step.status === 'accepted'" status="success" :text="originText" />
        <StellaBadge v-else-if="step.status === 'stale'" status="warning" text="需复核" />
        <StellaBadge v-else-if="step.optional" text="可跳过" />
      </div>
    </template>

    <div class="generation-step__body">
      <p v-if="basisText" class="generation-step__basis">依据已采纳的：{{ basisText }}</p>

      <StellaAlert
        v-if="!step.ready"
        type="info"
        title="前面的步骤还没采纳"
        :description="`先采纳：${waitingFor}。采纳后这一步才能生成或填写。`"
      />

      <StellaAlert
        v-else-if="step.status === 'stale'"
        type="warning"
        title="前面的步骤改过了，这一步需要复核"
        description="编辑区里是之前采纳的内容，没有自动重抽。可以让 AI 重新生成、直接修改，或者不改、保持原样继续。"
      />

      <StellaAlert v-if="failure" type="error" :title="failure.message" :description="failure.hint">
        <template v-if="needsReload" #actions>
          <StellaButton size="sm" variant="assist" @click="emit('reload')">重新读取</StellaButton>
        </template>
      </StellaAlert>
      <ul v-if="inventedIssues.length" class="generation-step__issues">
        <li v-for="(text, index) in inventedIssues" :key="index">{{ text }}</li>
      </ul>
      <ul v-else-if="issues.length" class="generation-step__issues">
        <li v-for="(item, index) in issues" :key="index"><code>{{ item.field }}</code> {{ item.message }}</li>
      </ul>

      <!-- 第 9 步：只由用户填写；D14 起可以让 AI 润色措辞（必须先有用户写的内容，不加人、不加关系或特点） -->
      <div v-if="step.step === 'people'" class="generation-step__workspace">
        <section class="generation-step__editor" aria-label="身边的人">
          <PeopleEditor
            ref="peopleEditor"
            :key="peopleKey"
            :initial="initialPeople"
            :disabled="!step.ready || Boolean(working)"
            @change="value => (peopleNow = value)"
          />
        </section>

        <section v-if="step.ready" class="generation-step__candidates" aria-label="AI 润色">
          <div class="generation-step__section-head">
            <h3 class="generation-step__section-title">AI 润色</h3>
            <StellaSegmented
              v-if="candidates.length > 1"
              :model-value="selected"
              :options="candidateOptions"
              size="sm"
              ariaLabel="已润色的版本"
              :disabled="working === 'generate'"
              @update:model-value="value => (selected = Number(value))"
            />
          </div>

          <div v-if="working === 'generate'" class="generation-step__generating" role="status">
            <StellaSpinner size="sm" />
            <span>正在润色……</span>
            <StellaButton variant="ghost" size="sm" @click="stop">停止</StellaButton>
          </div>

          <template v-if="current">
            <div class="generation-step__paper">
              <GenerationContentView :content="current.content" stacked />
            </div>
            <div class="generation-step__candidate-actions">
              <span class="generation-step__expires">{{ expiresText }}前有效，最多保留最近 {{ CANDIDATE_KEEP }} 个。</span>
              <StellaButton size="sm" :disabled="Boolean(working) || peopleUsingCurrent" @click="usePolished">
                {{ peopleUsingCurrent ? '编辑区正在用这个' : '用这个' }}
              </StellaButton>
            </div>
          </template>
          <StellaEmpty
            v-else-if="working !== 'generate'"
            size="sm"
            title="还没有润色过"
            description="写好身边的人以后，AI 可以把措辞整理通顺。它只改写你写过的内容，不会编造。"
          />

          <label class="generation-step__instruction">
            <span>给模型的补充要求（可空）</span>
            <StellaInput v-model="instruction" :maxlength="500" placeholder="例如：特点写短一点" :disabled="Boolean(working)" aria-label="给模型的补充要求" />
          </label>
          <div class="generation-step__generate">
            <StellaTooltip :content="POLISH_BLOCKED" :disabled="peopleNow.length > 0">
              <!-- 禁用的按钮收不到悬停，外面包一层让说明能出来 -->
              <span>
                <StellaButton :loading="working === 'generate'" :disabled="Boolean(working) || !peopleNow.length" @click="polish">
                  {{ candidates.length ? '再润色一次' : 'AI 润色' }}
                </StellaButton>
              </span>
            </StellaTooltip>
          </div>
        </section>
      </div>

      <div v-else-if="step.ready" class="generation-step__workspace">
        <!-- 统一编辑区（G8）：已采纳的内容预先填好，没采纳过就是空的，可以直接手写 -->
        <section class="generation-step__editor" aria-label="这一步的内容">
          <div class="generation-step__section-head">
            <h3 class="generation-step__section-title">这一步的内容</h3>
            <StellaBadge v-if="draftBadge.status" :status="draftBadge.status" :text="draftBadge.text" />
            <StellaBadge v-else :text="draftBadge.text" />
          </div>
          <!-- G9（D7）：外貌这一步可以附一张参考图，「AI 生成」时一起发送；只用于这一次生成 -->
          <div v-if="step.step === 'appearance'" class="generation-step__image">
            <span class="generation-step__image-label">参考图片（可选）</span>
            <StellaUpload
              v-model="image"
              :accept="IMAGE_ACCEPT"
              :max-size="IMAGE_MAX_BYTES"
              :disabled="Boolean(working)"
              placeholder="把图片拖到这里，或点击选择（PNG / JPEG / WebP，5 MB 以内）"
            />
            <p class="generation-step__image-hint">
              有图片时，「AI 生成」会把图片一起发给模型，只描写发色、眼睛、服饰、体态这些外观，不识别是谁。图片只用于这一次生成，不会存进会话。
            </p>
          </div>
          <GenerationContentEditor v-model="drafts" :step="step.step" :fields="fields" :refs="refs" :errors="fieldErrors" :disabled="Boolean(working)" />
        </section>

        <!-- AI 候选只是可选项：点「用这个」覆盖左边的编辑区 -->
        <section class="generation-step__candidates" aria-label="AI 候选">
          <div class="generation-step__section-head">
            <h3 class="generation-step__section-title">AI 候选</h3>
            <StellaSegmented
              v-if="candidates.length > 1"
              :model-value="selected"
              :options="candidateOptions"
              size="sm"
              ariaLabel="已抽取的候选"
              :disabled="working === 'generate'"
              @update:model-value="value => (selected = Number(value))"
            />
          </div>

          <div v-if="working === 'generate'" class="generation-step__generating" role="status">
            <StellaSpinner size="sm" />
            <span>正在抽取候选 {{ candidates.length + 1 }}……</span>
            <StellaButton variant="ghost" size="sm" @click="stop">停止</StellaButton>
          </div>

          <template v-if="current">
            <div class="generation-step__paper">
              <GenerationContentView :content="current.content" stacked />
            </div>
            <div class="generation-step__candidate-actions">
              <span class="generation-step__expires">
                <template v-if="current.source_image">根据你附的图片生成。</template>{{ expiresText }}前有效，最多保留最近 {{ CANDIDATE_KEEP }} 个。
              </span>
              <StellaButton size="sm" :disabled="Boolean(working) || usingCurrent" @click="useCandidate">
                {{ usingCurrent ? '编辑区正在用这个' : '用这个' }}
              </StellaButton>
            </div>
          </template>
          <StellaEmpty
            v-else-if="working !== 'generate'"
            size="sm"
            title="还没有候选"
            description="可以让 AI 写一份当参考，也可以不生成，直接在编辑区自己写。"
          />

          <label class="generation-step__instruction">
            <span>给模型的补充要求（可空）</span>
            <StellaInput v-model="instruction" :maxlength="500" placeholder="例如：更安静一点，不要写成学生" :disabled="Boolean(working)" aria-label="给模型的补充要求" />
          </label>
          <div class="generation-step__generate">
            <!-- G13（D11）：编辑区有内容时，「AI 生成」会把它作为草稿一起发送 -->
            <p v-if="!draftEmpty" class="generation-step__draft-note">会参考你已经写的内容</p>
            <StellaButton :loading="working === 'generate'" :disabled="Boolean(working)" @click="generate">
              {{ candidates.length ? '再抽一次' : 'AI 生成' }}
            </StellaButton>
          </div>
        </section>
      </div>
    </div>

    <template #footer>
      <div class="generation-step__footer">
        <template v-if="step.step === 'people'">
          <span class="generation-step__spacer" />
          <StellaButton v-if="step.status !== 'accepted'" variant="ghost" :disabled="Boolean(working)" @click="emit('next')">这一步先跳过</StellaButton>
          <StellaButton variant="primary" :loading="working === 'accept'" :disabled="!step.ready || Boolean(working)" @click="acceptPeople">
            {{ step.status === 'accepted' ? '保存修改' : '采纳，进入表情包' }}
          </StellaButton>
        </template>
        <template v-else-if="step.ready">
          <span v-if="primaryHint" class="generation-step__primary-hint">{{ primaryHint }}</span>
          <span class="generation-step__spacer" />
          <StellaButton v-if="step.optional && step.status === 'empty'" variant="ghost" :disabled="Boolean(working)" @click="emit('next')">这一步先跳过</StellaButton>
          <StellaButton
            variant="primary"
            :loading="working === 'accept' || working === 'keep'"
            :disabled="draftEmpty || Boolean(working)"
            @click="submit"
          >
            {{ primaryText }}
          </StellaButton>
        </template>
      </div>
    </template>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  feedback,
  StellaAlert,
  StellaBadge,
  StellaButton,
  StellaEmpty,
  StellaGlassCard,
  StellaInput,
  StellaSegmented,
  StellaSpinner,
  StellaTooltip,
  StellaUpload
} from '@/components/ui'
import { isCanceled, requestFailure, type RequestFailure } from '@/api/response'
import {
  CANDIDATE_KEEP,
  candidatesOf,
  IMAGE_ACCEPT,
  IMAGE_MAX_BYTES,
  imageInputFrom,
  generationIssuesOf,
  newOperationId,
  roleGenerationService,
  type GenerationContent,
  type GenerationIssue,
  type GenerationPerson,
  type GenerationSession,
  type GenerationStepView
} from '@/api/roleGeneration'
import { draftFields, draftForGeneration, draftsFrom, isDraftEmpty, looseContent, parseDrafts, sameDrafts, type Drafts } from '@/utils/generationDraft'
import { contentProblems, VOICE_V2_PROMPT, worldRefsFor } from '@/utils/generationForms'
import { formatProjectDateTime } from '@/utils/time'
import GenerationContentEditor from './GenerationContentEditor.vue'
import GenerationContentView from './GenerationContentView.vue'
import PeopleEditor from './PeopleEditor.vue'
import { STEP_HINTS } from './labels'
import { describeInvented, POLISH_BLOCKED } from '@/utils/peoplePolish'

/**
 * 生成链的一步（B5 §3、§4；v1.1.1 G8 统一编辑区）。
 * - 每步固定一个编辑区：打开时填入已采纳的内容，没采纳过就是空的；用户可以不生成、自己写完直接采纳
 * - AI 候选（最近 3 个，D5）显示在旁边，「用这个」覆盖编辑区；编辑区里有手写或改过的内容时先确认
 * - 采纳：来自候选且没改过 → candidate_id；改过 → candidate_id + content（user_edited）；
 *   手写或改已采纳的内容 → 只带 content（user，B5 §81）；已采纳且没改 → 直接下一步；需复核且没改 → 保持原样
 * 写操作都带新的 operation_id；生成的 202 重试在 service 里做。结果交给父组件替换会话。
 */
/** steps：整个会话的步骤，表单要从已采纳的上游（地点、季节、天气、时段）取可选项 */
/** promptVersion：会话的提示词版本；第 6 版按第 2 版说话方式（五档 + 别扭）出表单和校验（G40，D29） */
const props = defineProps<{ roleId: string; step: GenerationStepView; steps: GenerationStepView[]; titles: Record<string, string>; nextLabel: string; promptVersion?: string | null }>()
const voiceV2 = computed(() => props.promptVersion === VOICE_V2_PROMPT)
const emit = defineEmits<{ session: [session: GenerationSession]; reload: []; next: [] }>()

/** 编辑区内容的来处：决定提交方式和「覆盖前要不要确认」 */
type DraftBasis = { kind: 'accepted' | 'blank' } | { kind: 'candidate'; candidateId: string }

const working = ref<'' | 'generate' | 'accept' | 'keep'>('')
const failure = ref<RequestFailure | null>(null)
const issues = ref<GenerationIssue[]>([])
const fieldErrors = ref<Record<string, string>>({})
const selected = ref(0)
const instruction = ref('')
const peopleEditor = ref<InstanceType<typeof PeopleEditor> | null>(null)
const drafts = ref<Drafts>({})
/** G9：外貌步骤附带的参考图；换步骤时组件按 step 重建，图片随之清掉 */
const image = ref<File | null>(null)
const basis = ref<DraftBasis>({ kind: 'blank' })
/** 来处的原样草稿：和它比就知道用户改没改 */
const basisDrafts = ref<Drafts>({})
let controller: AbortController | null = null

const candidates = computed(() => candidatesOf(props.step))
const current = computed(() => candidates.value[selected.value] ?? null)
/** 字段集合覆盖已采纳内容和所有候选，「用这个」换内容时编辑框不增不减 */
const fields = computed(() => draftFields(props.step.step, [props.step.content, ...candidates.value.map(item => item.content)], voiceV2.value))
/** 表单的可选项：第 6、7 步自己定义的季节、时段随编辑实时更新 */
const refs = computed(() => worldRefsFor(props.step.step, props.steps, looseContent(fields.value, drafts.value), voiceV2.value))

const draftEmpty = computed(() => isDraftEmpty(props.step.step, fields.value, drafts.value))
const modified = computed(() => !sameDrafts(fields.value, drafts.value, basisDrafts.value))
const usingCurrent = computed(() => basis.value.kind === 'candidate' && basis.value.candidateId === current.value?.candidate_id && !modified.value)
/** 「来自候选」只在那个候选还在时成立；过期或被挤掉后按用户写的提交 */
const liveCandidateId = computed(() => {
  const value = basis.value
  if (value.kind !== 'candidate') return null
  return candidates.value.some(item => item.candidate_id === value.candidateId) ? value.candidateId : null
})

const candidateLabel = (index: number) => (index === 0 ? '最新' : `之前 ${index}`)
const candidateOptions = computed(() => candidates.value.map((_, index) => ({ label: candidateLabel(index), value: index })))
const expiresText = computed(() => (current.value ? formatProjectDateTime(new Date(current.value.expires_at), { hour: '2-digit', minute: '2-digit', hour12: false }) : '30 分钟内'))
const basisText = computed(() => props.step.dependencies.map(name => props.titles[name]).join('、'))
const waitingFor = basisText
const originText = computed(() => ({ llm: '已采纳', user_edited: '已采纳 · 改写过', user: '已采纳 · 你写的' }[props.step.origin ?? 'llm'] ?? '已采纳'))
const needsReload = computed(() => ['GENERATION_INPUT_CONFLICT', 'GENERATION_REVISION_CONFLICT', 'GENERATION_CANDIDATE_EXPIRED', 'GENERATION_STEP_NOT_READY'].includes(failure.value?.code ?? ''))

const draftBadge = computed<{ status: 'success' | 'info' | null; text: string }>(() => {
  if (draftEmpty.value) return { status: null, text: '空白' }
  const value = basis.value
  if (value.kind === 'candidate') {
    // 再抽之后序号会变：按 candidate_id 现查；候选已过期或被挤掉时按「你写的」提交
    const index = candidates.value.findIndex(item => item.candidate_id === value.candidateId)
    const label = index >= 0 ? candidateLabel(index) : '已失效，按你写的提交'
    return { status: 'info', text: modified.value ? `改过的候选（${label}）` : `来自候选（${label}）` }
  }
  if (value.kind === 'accepted') return modified.value ? { status: 'info', text: '改过，还没采纳' } : { status: 'success', text: '已采纳的内容' }
  return { status: 'info', text: '你写的' }
})

/** 已采纳（或需复核）且没改过：主按钮不再提交内容 */
const unchangedAccepted = computed(() => basis.value.kind === 'accepted' && !modified.value && props.step.status !== 'empty')

const primaryText = computed(() => {
  if (unchangedAccepted.value) return props.step.status === 'stale' ? `保持原样，${props.nextLabel}` : props.nextLabel
  return `采纳，${props.nextLabel}`
})

const primaryHint = computed(() => (draftEmpty.value ? '编辑区还是空的：自己写，或者让 AI 生成后点「用这个」' : ''))

const peopleKey = computed(() => `${props.step.revision}`)
/** 编辑区里当前列出的人（PeopleEditor 每次变化都报上来） */
const peopleNow = ref<GenerationPerson[]>([])
/** 「用这个」换进来的润色版本：编辑区没再改过时，采纳只带 candidate_id（origin:llm） */
const peopleBasis = ref<{ candidateId: string; snapshot: string } | null>(null)
const peopleSnapshot = (rows: GenerationPerson[]) => JSON.stringify(rows)
const peopleUsingCurrent = computed(() =>
  peopleBasis.value !== null && peopleBasis.value.candidateId === current.value?.candidate_id && peopleBasis.value.snapshot === peopleSnapshot(peopleNow.value)
)
/** D14：GENERATION_PERSON_INVENTED 的 issues 指向 people[i].name / relation / traits[j]，换成「哪个人、哪一项」 */
const inventedIssues = computed(() => (failure.value?.code === 'GENERATION_PERSON_INVENTED' ? describeInvented(issues.value, peopleNow.value) : []))
const initialPeople = computed<GenerationPerson[]>(() => {
  const rows = (props.step.content as { people?: GenerationPerson[] } | null)?.people
  return Array.isArray(rows) ? rows : []
})

function load(content: GenerationContent | null, next: DraftBasis) {
  const filled = draftsFrom(props.step.step, fields.value, content, voiceV2.value)
  drafts.value = filled
  basisDrafts.value = { ...filled }
  basis.value = next
  fieldErrors.value = {}
}

// 打开步骤或采纳后（revision 变了）：编辑区重新填入已采纳的内容。
// 用多源形式逐项比较：会话刷新（新候选到达）时 step 对象会换，但步骤和版本没变，不能清掉用户正在写的内容
watch([() => props.step.step, () => props.step.revision], () => {
  load(props.step.content, props.step.content ? { kind: 'accepted' } : { kind: 'blank' })
}, { immediate: true })

// 新候选到达时切到最新的那个；不动编辑区
watch(() => candidates.value[0]?.candidate_id, () => {
  selected.value = 0
})

watch([() => props.step.step, () => props.step.revision], () => {
  peopleBasis.value = null
})

watch(() => props.step.step, () => {
  failure.value = null
  issues.value = []
  instruction.value = ''
})

function fail(error: unknown) {
  failure.value = requestFailure(error)
  issues.value = generationIssuesOf(failure.value.details)
}

const DRAFT_ISSUE = /^draft\.([^.[]+)/

/**
 * D11：草稿没通过后端的宽松校验（超长、写法不允许）。issues 的 field 是 `draft.<字段>…`，
 * 标到编辑区对应的字段上，换成说清楚该怎么办的提示；整份草稿不合格（field 是 `draft`）只给总提示。
 */
function failDraft(error: unknown): boolean {
  const caught = requestFailure(error)
  const rows = generationIssuesOf(caught.details).filter(item => item.field === 'draft' || item.field.startsWith('draft.'))
  if (caught.code !== 'GENERATION_CANDIDATE_INVALID' || !rows.length) return false
  const marked: Record<string, string> = {}
  for (const row of rows) {
    const key = DRAFT_ISSUE.exec(row.field)?.[1]
    if (key) marked[key] = '太长了，或者有不允许的写法（例如代码、文件路径），改短一点再生成'
  }
  fieldErrors.value = marked
  failure.value = {
    ...caught,
    message: '编辑区的内容没通过检查，这次没有生成。',
    hint: Object.keys(marked).length ? '按标红的字段改好再生成。' : '编辑区里有这一步不认识的字段，清空后再生成。'
  }
  issues.value = []
  return true
}

async function useCandidate() {
  const candidate = current.value
  if (!candidate) return
  // 有手写或改过的内容才确认；空白、或者只是另一个没改过的候选/已采纳内容，直接覆盖
  const wouldLose = !draftEmpty.value && (basis.value.kind === 'blank' || modified.value)
  if (wouldLose) {
    const ok = await feedback.confirm({
      title: '覆盖编辑区？',
      message: '编辑区里有你写的或改过的内容，用这个候选会把它们换掉，换掉后找不回来。',
      confirmText: '覆盖',
      cancelText: '先不换'
    })
    if (!ok) return
  }
  load(candidate.content, { kind: 'candidate', candidateId: candidate.candidate_id })
}

async function generate() {
  if (!props.step.required_depends_on) return
  working.value = 'generate'
  failure.value = null
  issues.value = []
  controller = new AbortController()
  try {
    // D7：只有外貌这一步带图；读不成白名单类型时不发请求，直接说明
    const attached = props.step.step === 'appearance' && image.value ? await imageInputFrom(image.value) : null
    if (props.step.step === 'appearance' && image.value && !attached) {
      failure.value = { status: null, code: 'UNSUPPORTED_MEDIA_TYPE', message: '这张图片的格式不受支持。', hint: '换一张 PNG、JPEG 或 WebP 图片。' }
      return
    }
    // G13（D11）：编辑区不为空就把它作为草稿发送；结构化字段写坏时先让用户改，不猜
    const pending = draftForGeneration(props.step.step, fields.value, drafts.value)
    fieldErrors.value = pending.errors
    if (Object.keys(pending.errors).length) {
      failure.value = { status: null, code: 'DRAFT_INVALID', message: '编辑区里有一项是以前手写的，格式读不出来。', hint: '在那一项点「清空，改用表单」后再生成。' }
      return
    }
    await roleGenerationService.generate(props.roleId, props.step.step, {
      operation_id: newOperationId(),
      depends_on: props.step.required_depends_on,
      ...(instruction.value.trim() ? { instruction: instruction.value.trim() } : {}),
      ...(attached ? { image: attached } : {}),
      ...(pending.draft ? { draft: pending.draft } : {})
    }, controller.signal)
    emit('reload')
  } catch (error) {
    if (!isCanceled(error) && !failDraft(error)) fail(error)
  } finally {
    controller = null
    working.value = ''
  }
}

/** G16（D14）：把编辑区里的人作为草稿发去润色；必须先有内容，后端没有内容时返回 422 GENERATION_PEOPLE_INPUT_REQUIRED */
async function polish() {
  if (!props.step.required_depends_on || !peopleNow.value.length) return
  if (peopleEditor.value?.hasUnsaved()) {
    failure.value = { status: null, code: 'UNSAVED_PERSON', message: '下面还有一个人没点「添加这个人」。', hint: '先添加或清空表单，再润色。' }
    issues.value = []
    return
  }
  working.value = 'generate'
  failure.value = null
  issues.value = []
  controller = new AbortController()
  try {
    await roleGenerationService.generate(props.roleId, 'people', {
      operation_id: newOperationId(),
      depends_on: props.step.required_depends_on,
      ...(instruction.value.trim() ? { instruction: instruction.value.trim() } : {}),
      draft: { people: peopleNow.value.map(person => ({ ...person })) }
    }, controller.signal)
    emit('reload')
  } catch (error) {
    if (!isCanceled(error)) fail(error)
  } finally {
    controller = null
    working.value = ''
  }
}

/** 润色结果「用这个」：编辑区总是有用户写的内容，换之前一律确认 */
async function usePolished() {
  const candidate = current.value
  const rows = (candidate?.content as { people?: GenerationPerson[] } | undefined)?.people
  if (!candidate || !Array.isArray(rows)) return
  const ok = await feedback.confirm({
    title: '用润色后的版本？',
    message: '编辑区里你写的身边的人会整份换成润色后的版本，换掉后找不回来。',
    confirmText: '换成这个',
    cancelText: '先不换'
  })
  if (!ok) return
  peopleEditor.value?.replace(rows)
  peopleBasis.value = { candidateId: candidate.candidate_id, snapshot: peopleSnapshot(rows) }
}

function stop() {
  controller?.abort()
}

async function submit() {
  if (draftEmpty.value || working.value) return
  if (unchangedAccepted.value) {
    if (props.step.status === 'stale') await keep()
    else emit('next')
    return
  }
  const candidateId = liveCandidateId.value
  let content: GenerationContent | undefined
  // 来自候选且没改过：只带 candidate_id（origin:llm）；其余都带编辑区的内容
  if (!(candidateId && !modified.value)) {
    const parsed = parseDrafts(props.step.step, fields.value, drafts.value, voiceV2.value)
    fieldErrors.value = parsed.errors
    if (!parsed.content) {
      failure.value = { status: null, code: 'DRAFT_INVALID', message: '编辑区里有一项是以前手写的，格式读不出来。', hint: '在那一项点「清空，改用表单」后再采纳。' }
      issues.value = []
      return
    }
    // 结构化字段先在前端按后端的数量和长度规则检查一遍，问题标在对应的表单下面
    const problems = contentProblems(props.step.step, fields.value.map(field => field.key), parsed.content, refs.value)
    if (Object.keys(problems).length) {
      fieldErrors.value = problems
      failure.value = { status: null, code: 'DRAFT_INVALID', message: `还有 ${Object.keys(problems).length} 项不符合要求，没有采纳。`, hint: '按每一项下面的红字改好再采纳。' }
      issues.value = []
      return
    }
    content = parsed.content
  }
  await accept({ ...(candidateId ? { candidate_id: candidateId } : {}), ...(content ? { content } : {}) })
}

async function acceptPeople() {
  if (peopleEditor.value?.hasUnsaved()) {
    failure.value = { status: null, code: 'UNSAVED_PERSON', message: '下面还有一个人没点「添加这个人」。', hint: '先添加或清空表单，再采纳。' }
    return
  }
  const content = peopleEditor.value?.read()
  if (!content) return
  // 用了润色版本且没再改：只带 candidate_id；改过带 candidate_id + content（user_edited）；其余是用户写的
  const basis = peopleBasis.value
  const live = basis && candidates.value.some(item => item.candidate_id === basis.candidateId) ? basis : null
  if (live && live.snapshot === peopleSnapshot(content.people)) await accept({ candidate_id: live.candidateId })
  else await accept({ ...(live ? { candidate_id: live.candidateId } : {}), content })
}

async function accept(body: { candidate_id?: string; content?: GenerationContent }) {
  working.value = 'accept'
  failure.value = null
  issues.value = []
  try {
    const result = await roleGenerationService.accept(props.roleId, props.step.step, {
      operation_id: newOperationId(),
      expected_revision: props.step.revision,
      ...body
    })
    emit('session', result)
    emit('next')
  } catch (error) {
    fail(error)
  } finally {
    working.value = ''
  }
}

async function keep() {
  working.value = 'keep'
  failure.value = null
  try {
    emit('session', await roleGenerationService.keep(props.roleId, props.step.step, { operation_id: newOperationId(), expected_revision: props.step.revision }))
    emit('next')
  } catch (error) {
    fail(error)
  } finally {
    working.value = ''
  }
}

onBeforeUnmount(() => controller?.abort())
</script>

<style scoped>
.generation-step__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
  width: 100%;
}

.generation-step__title {
  margin: 0;
  font-size: var(--font-size-subhead);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.generation-step__hint,
.generation-step__basis,
.generation-step__expires,
.generation-step__primary-hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.generation-step__body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.generation-step__issues {
  margin: 0;
  padding-left: var(--spacing-lg);
  font-size: var(--font-size-small);
  color: var(--color-error);
}

.generation-step__workspace {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
  gap: var(--spacing-lg);
  align-items: start;
}

@media (max-width: 1100px) {
  .generation-step__workspace {
    grid-template-columns: minmax(0, 1fr);
  }
}

.generation-step__editor,
.generation-step__candidates {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-width: 0;
}

.generation-step__candidates {
  padding: var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  background: var(--color-bg-tertiary);
}

.generation-step__image {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.generation-step__image-label {
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.generation-step__image-hint {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.generation-step__section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.generation-step__section-title {
  margin: 0;
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.generation-step__generating {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-text-secondary);
}

.generation-step__paper {
  max-height: 480px;
  overflow: auto;
  padding: var(--spacing-md);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  background: var(--color-bg-primary);
}

.generation-step__candidate-actions,
.generation-step__generate {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.generation-step__generate {
  justify-content: flex-end;
}

.generation-step__draft-note {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.generation-step__instruction {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.generation-step__footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
  width: 100%;
}

.generation-step__spacer {
  flex: 1;
}
</style>
