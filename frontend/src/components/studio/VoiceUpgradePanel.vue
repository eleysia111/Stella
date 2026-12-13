<template>
  <StellaGlassCard title="说话方式" chip="第 1 版" padding="lg">
    <p class="voice-upgrade__text">
      这个角色还是第 1 版的说话方式：关系只分陌生、熟人、亲近三档，动心和恋人都按亲近说话。
      升级成第 2 版后分成陌生、熟人、亲近、动心、恋人五档，另有别扭时的提醒和上限。
    </p>
    <p class="voice-upgrade__hint">
      用当前使用中的对话供应商改写（调用两次模型，可能要一两分钟），先给你看新旧对照，确认后才保存；保存前会把整个角色包备份一份。不升级也照常能用。
      写过笔记的角色，升级后笔记会提示「和角色文件对不上」，按提示让 AI 重新整理一次就好。
    </p>
    <StellaInlineError v-if="failure" :error="failure" />
    <div class="voice-upgrade__actions">
      <StellaButton :loading="previewing" @click="startPreview">{{ previewing ? '正在改写，最长约 2 分钟' : '升级说话方式' }}</StellaButton>
    </div>

    <StellaModal :visible="Boolean(preview)" title="升级说话方式：新旧对照" width="960px" @update:visible="value => !value && discard()">
      <template v-if="preview">
        <StellaAlert
          type="info"
          title="还没有保存"
          :description="`这是 ${preview.model} 改写的结果，${expiryText}。不满意就关掉，角色文件不会变。`"
        />
        <StellaAlert
          v-if="preview.preview.new.prompt_opener_replaced"
          type="info"
          title="人设开头会换成新模板"
          description="旧模板开头那句「你扮演下面笔记描述的角色」会换成「你是（她的名字）。这里是微信，你在跟人聊天」的写法，人设正文不变。"
        />

        <h3 class="voice-upgrade__heading">各档提醒与上限</h3>
        <StellaTable :data="rows" :columns="COLUMNS" row-key="key">
          <template #cell-oldReminder="{ row }">
            <span class="voice-upgrade__old">{{ row.oldReminder }}</span>
            <span class="voice-upgrade__limit">{{ row.oldLimit }}</span>
          </template>
          <template #cell-newReminder="{ row }">
            <span>{{ row.newReminder }}</span>
            <span class="voice-upgrade__limit">{{ row.newLimit }}</span>
          </template>
          <template #cell-newExamples="{ row }">
            <span class="voice-upgrade__examples">{{ row.newExamples }}</span>
          </template>
        </StellaTable>
        <p class="voice-upgrade__hint">「不要这样说 → 要这样说」：原来 {{ avoidPreferCount(preview.preview.old.voice) }} 组，升级后 {{ avoidPreferCount(preview.preview.new.voice) }} 组。</p>

        <StellaCollapse v-model="samplesOpen" :items="SAMPLE_ITEMS">
          <template #old>
            <StellaCodeBlock :code="preview.preview.old.assembled_prompt_sample" max-height="360px" aria-label="升级前的提示词样本" />
          </template>
          <template #new>
            <StellaCodeBlock :code="preview.preview.new.assembled_prompt_sample" max-height="360px" aria-label="升级后的提示词样本" />
          </template>
        </StellaCollapse>
        <StellaInlineError v-if="confirmFailure" :error="confirmFailure" />
      </template>
      <template #footer>
        <StellaButton variant="ghost" :disabled="confirming" @click="discard">不升级</StellaButton>
        <StellaButton variant="primary" :loading="confirming" :disabled="expired" @click="confirm">保存升级</StellaButton>
      </template>
    </StellaModal>
  </StellaGlassCard>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  StellaAlert,
  StellaButton,
  StellaCodeBlock,
  StellaCollapse,
  StellaGlassCard,
  StellaInlineError,
  StellaModal,
  StellaTable,
  feedback,
  type StellaTableColumn
} from '@/components/ui'
import { notebookService } from '@/api/notebook'
import { requestFailure, type RequestFailure } from '@/api/response'
import { roleStudioService, type VoiceUpgradePreview, type VoiceUpgradeResult } from '@/api/roleStudio'
import { avoidPreferCount, voiceCompareRows } from '@/utils/voiceUpgrade'

/**
 * G40「升级说话方式」（D29 §5、K66）：只对第 1 版数据角色出现（角色详情 voice_schema = 1）。
 * 预览用笔记接口给的 source_revision（与 K66 同一个算法）；预览 10 分钟内有效，过期后「保存升级」变灰，要重新预览。
 * 保存成功交给父页刷新：角色变成第 2 版，这张卡随之消失，「有修改尚未生效」由注册表的 pending_restart 显示。
 */
const props = defineProps<{ roleId: string }>()
const emit = defineEmits<{ upgraded: [result: VoiceUpgradeResult] }>()

const COLUMNS: StellaTableColumn[] = [
  { prop: 'band', label: '档位', width: 72 },
  { prop: 'oldReminder', label: '现在', minWidth: 220 },
  { prop: 'newReminder', label: '升级后', minWidth: 220 },
  { prop: 'newExamples', label: '升级后的范例', minWidth: 260 }
]
const SAMPLE_ITEMS = [
  { name: 'old', title: '现在的提示词样本', description: '亲近、平静、记忆正常时拼出来的完整提示词' },
  { name: 'new', title: '升级后的提示词样本', description: '恋人、正在别扭时拼出来的完整提示词' }
]

const previewing = ref(false)
const failure = ref<RequestFailure | null>(null)
const preview = ref<VoiceUpgradePreview | null>(null)
const confirming = ref(false)
const confirmFailure = ref<RequestFailure | null>(null)
const samplesOpen = ref<string[]>([])
const now = ref(Date.now())
let expiresAt = 0
let timer: ReturnType<typeof setInterval> | null = null
let controller: AbortController | null = null

const rows = computed(() => (preview.value ? voiceCompareRows(preview.value.preview.old.voice, preview.value.preview.new.voice) : []))
const expired = computed(() => Boolean(preview.value) && now.value >= expiresAt)
const expiryText = computed(() => {
  if (expired.value) return '预览已经过期，要重新生成一次'
  const minutes = Math.max(1, Math.ceil((expiresAt - now.value) / 60000))
  return `${minutes} 分钟内保存有效`
})

function stopTimer() {
  if (timer) clearInterval(timer)
  timer = null
}

async function startPreview() {
  controller?.abort()
  const current = (controller = new AbortController())
  previewing.value = true
  failure.value = null
  try {
    const { source_revision: revision } = await notebookService.get(props.roleId, current.signal)
    const value = await roleStudioService.previewVoiceUpgrade(props.roleId, revision, current.signal)
    expiresAt = Date.now() + value.expires_in_seconds * 1000
    now.value = Date.now()
    stopTimer()
    timer = setInterval(() => (now.value = Date.now()), 15_000)
    confirmFailure.value = null
    samplesOpen.value = []
    preview.value = value
  } catch (caught) {
    if (current.signal.aborted) return
    failure.value = requestFailure(caught)
  } finally {
    if (controller === current) previewing.value = false
  }
}

function discard() {
  if (confirming.value) return
  preview.value = null
  stopTimer()
}

async function confirm() {
  const value = preview.value
  if (!value || expired.value) return
  confirming.value = true
  confirmFailure.value = null
  try {
    const result = await roleStudioService.confirmVoiceUpgrade(props.roleId, value)
    preview.value = null
    stopTimer()
    feedback.notify({
      type: 'success',
      title: '说话方式已升级',
      message: `原来的角色包备份在 ${result.backup_path}${result.requires_restart ? '。重新加载角色后生效。' : '。'}`
    })
    emit('upgraded', result)
  } catch (caught) {
    confirmFailure.value = requestFailure(caught)
  } finally {
    confirming.value = false
  }
}

onBeforeUnmount(() => {
  controller?.abort()
  stopTimer()
})
</script>

<style scoped>
.voice-upgrade__text {
  margin: 0;
  line-height: var(--line-height-relaxed);
  color: var(--color-text-secondary);
}

.voice-upgrade__hint {
  margin: 0;
  font-size: var(--font-size-small);
  line-height: var(--line-height-normal);
  color: var(--color-text-tertiary);
}

.voice-upgrade__actions {
  display: flex;
  justify-content: flex-end;
}

.voice-upgrade__heading {
  margin: var(--spacing-md) 0 var(--spacing-sm);
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-primary);
}

.voice-upgrade__old {
  color: var(--color-text-secondary);
}

.voice-upgrade__limit {
  display: block;
  margin-top: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
  font-variant-numeric: tabular-nums;
}

.voice-upgrade__examples {
  line-height: var(--line-height-normal);
}
</style>
