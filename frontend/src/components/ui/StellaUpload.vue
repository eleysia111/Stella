<template>
  <div
    class="stella-upload"
    :class="{ 'is-error': Boolean(shownError), 'is-disabled': disabled, 'is-loading': loading, 'is-dragover': dragover, 'has-file': !multiple && Boolean(modelValue) }"
    :aria-busy="loading || undefined"
    @dragenter="onDragEnter"
    @dragover="onDragOver"
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <div
      v-if="multiple || !modelValue"
      ref="zoneEl"
      class="stella-upload__zone"
      role="button"
      :tabindex="inert ? -1 : 0"
      :aria-disabled="inert || undefined"
      :aria-describedby="limitId"
      @click="openPicker"
      @keydown.enter.prevent="openPicker"
      @keydown.space.prevent="openPicker"
    >
      <ElIcon v-if="loading" class="stella-upload__icon is-spinning" aria-hidden="true"><Loading /></ElIcon>
      <ElIcon v-else class="stella-upload__icon" aria-hidden="true"><UploadFilled /></ElIcon>
      <p class="stella-upload__hint">{{ loading ? loadingText : dragover ? '松开鼠标放下文件' : placeholder }}</p>
      <p :id="limitId" class="stella-upload__limit">{{ limitText }}</p>
      <button
        v-if="multiple && directory"
        type="button"
        class="stella-upload__folder"
        :disabled="inert"
        @click.stop="openFolderPicker"
        @keydown.enter.stop
        @keydown.space.stop
      >
        选择文件夹（只读这一层）
      </button>
    </div>

    <div v-else class="stella-upload__file">
      <img v-if="previewUrl" :src="previewUrl" alt="" class="stella-upload__thumb" />
      <span v-else class="stella-upload__thumb is-doc" aria-hidden="true"><ElIcon><Document /></ElIcon></span>
      <div class="stella-upload__meta">
        <p class="stella-upload__name" :title="modelValue.name">{{ modelValue.name }}</p>
        <p class="stella-upload__size">
          {{ loading ? loadingText : dragover ? '松开鼠标替换这个文件' : formatSize(modelValue.size) }}
        </p>
      </div>
      <ElIcon v-if="loading" class="stella-upload__spinner is-spinning" aria-hidden="true"><Loading /></ElIcon>
      <button
        v-else
        type="button"
        class="stella-upload__remove"
        :aria-label="`移除 ${modelValue.name}`"
        :disabled="disabled"
        @click="remove"
      >
        <ElIcon aria-hidden="true"><Close /></ElIcon>
      </button>
    </div>

    <input
      ref="inputEl"
      class="stella-upload__input"
      type="file"
      tabindex="-1"
      aria-hidden="true"
      :accept="accept"
      :multiple="multiple"
      :disabled="inert"
      @change="onInputChange"
    />
    <input
      v-if="multiple && directory"
      ref="folderEl"
      class="stella-upload__input"
      type="file"
      tabindex="-1"
      aria-hidden="true"
      webkitdirectory
      :disabled="inert"
      @change="onFolderChange"
    />
    <p v-if="shownError" class="stella-upload__error" role="alert">{{ shownError }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ElIcon } from 'element-plus'
import { Close, Document, Loading, UploadFilled } from '@element-plus/icons-vue'

/**
 * 选文件与校验（积木规范 §4.2）。点击或拖放选一个文件；选中后显示文件名、大小和移除按钮，图片显示缩略图。
 * 只校验扩展名与大小，**不在前端解压或解析包内容**（路线图裁决）；上传由调用方在确认后自己发。
 *
 * 拖放靠网页自己的 drop 事件，所以 Tauri 主窗口必须 `dragDropEnabled: false`（v1.1.2 G12），
 * 否则系统拖放被宿主截走，这里收不到。没落在上传区的文件由 `@/utils/dropGuard` 拦下，避免窗口被导航到文件。
 * 不用 ElUpload 的 drag：它按 accept 静默丢掉不合格的文件，用户看不到「格式不对」的提示。
 */
const props = withDefaults(
  defineProps<{
    modelValue: File | null
    /** 逗号分隔的扩展名，如 ".sor,.stella,.zip" */
    accept: string
    /** 字节 */
    maxSize: number
    placeholder?: string
    disabled?: boolean
    /** 调用方正在处理选中的文件（上传、读取）时置 true：不能换文件，也不能移除 */
    loading?: boolean
    loadingText?: string
    /** 调用方的错误（例如上传失败）；本地校验错误优先显示 */
    error?: string
    /** 额外校验，返回错误文案或 null */
    beforeUpload?: (file: File) => string | null
    /**
     * 多文件模式（v1.1.3 G17）：可以一次拖入或选择多个文件，经 `select` 整批交给调用方，不持有 modelValue、
     * 不按扩展名和大小过滤（调用方或后端逐个判断，避免悄悄丢文件）；`limitHint` 替代默认的限制说明。
     */
    multiple?: boolean
    /** 多文件模式下另给「选择文件夹」：只取这一层的文件，不读子文件夹（拖入文件夹同理） */
    directory?: boolean
    limitHint?: string
  }>(),
  {
    placeholder: '把文件拖到这里，或点击选择',
    disabled: false,
    loading: false,
    loadingText: '正在处理…',
    error: '',
    beforeUpload: undefined,
    multiple: false,
    directory: false,
    limitHint: ''
  }
)

const emit = defineEmits<{ 'update:modelValue': [file: File | null]; select: [files: File[]] }>()

const limitId = `stella-upload-limit-${Math.random().toString(36).slice(2, 10)}`

const localError = ref('')
const dragover = ref(false)
let dragDepth = 0
const zoneEl = ref<HTMLElement | null>(null)
const inputEl = ref<HTMLInputElement | null>(null)
const folderEl = ref<HTMLInputElement | null>(null)

const inert = computed(() => props.disabled || props.loading)
const shownError = computed(() => localError.value || props.error)
const extensions = computed(() => props.accept.split(',').map(item => item.trim().toLowerCase()).filter(Boolean))
const limitText = computed(() => props.limitHint || `支持 ${extensions.value.join(' / ')}，不超过 ${formatSize(props.maxSize)}`)

// 缩略图用 object URL；换文件、移除、卸载时都要释放，避免泄漏
const previewUrl = ref('')
function releasePreview() {
  if (previewUrl.value) URL.revokeObjectURL(previewUrl.value)
  previewUrl.value = ''
}
watch(
  () => props.modelValue,
  file => {
    releasePreview()
    if (file && file.type.startsWith('image/')) previewUrl.value = URL.createObjectURL(file)
  },
  { immediate: true }
)
onBeforeUnmount(releasePreview)

function formatSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

function validate(file: File): string | null {
  const name = file.name.toLowerCase()
  if (extensions.value.length && !extensions.value.some(ext => name.endsWith(ext))) {
    return `文件格式不对，只支持 ${extensions.value.join(' / ')}`
  }
  if (file.size > props.maxSize) return `文件太大（${formatSize(file.size)}），上限 ${formatSize(props.maxSize)}`
  if (file.size === 0) return '文件是空的'
  return props.beforeUpload?.(file) ?? null
}

function take(file: File) {
  const message = validate(file)
  localError.value = message ?? ''
  // 校验失败时保留原来选中的文件，只提示错误
  if (!message) emit('update:modelValue', file)
}

function openPicker() {
  if (inert.value) return
  inputEl.value?.click()
}

function onInputChange(event: Event) {
  const input = event.target as HTMLInputElement
  const files = [...(input.files ?? [])]
  // 清空，下次选同一个文件也会触发 change
  input.value = ''
  if (props.multiple) {
    if (files.length) emitBatch(files)
    return
  }
  if (files[0]) take(files[0])
}

function openFolderPicker() {
  if (inert.value) return
  folderEl.value?.click()
}

/** 选文件夹：webkitRelativePath 是「文件夹/文件」才是这一层的，更深的跳过 */
function onFolderChange(event: Event) {
  const input = event.target as HTMLInputElement
  const files = [...(input.files ?? [])].filter(file => (file.webkitRelativePath || file.name).split('/').length <= 2)
  input.value = ''
  emitBatch(files)
}

function emitBatch(files: File[]) {
  localError.value = files.length ? '' : '这个文件夹的这一层里没有文件'
  if (files.length) emit('select', files)
}

/** 拖入的文件夹只读这一层：readEntries 一次最多给 100 个，读到空为止；子文件夹跳过 */
async function topLevelFiles(entry: FileSystemDirectoryEntry): Promise<File[]> {
  const reader = entry.createReader()
  const entries: FileSystemEntry[] = []
  for (;;) {
    const batch = await new Promise<FileSystemEntry[]>((resolve, reject) => reader.readEntries(resolve, reject))
    if (!batch.length) break
    entries.push(...batch)
  }
  const fileEntries = entries.filter((item): item is FileSystemFileEntry => item.isFile)
  return Promise.all(fileEntries.map(item => new Promise<File>((resolve, reject) => item.file(resolve, reject))))
}

async function dropBatch(transfer: DataTransfer) {
  const entries = [...transfer.items].map(item => item.webkitGetAsEntry?.() ?? null)
  if (!entries.some(entry => entry?.isDirectory)) {
    emitBatch([...transfer.files])
    return
  }
  try {
    const files: File[] = []
    for (const [index, entry] of entries.entries()) {
      if (entry?.isDirectory) files.push(...(await topLevelFiles(entry as FileSystemDirectoryEntry)))
      else {
        const file = transfer.items[index]?.getAsFile()
        if (file) files.push(file)
      }
    }
    emitBatch(files)
  } catch (error) {
    localError.value = `读不出拖进来的文件夹（${error instanceof Error ? error.name : '未知错误'}），可以改用「选择文件夹」`
  }
}

const carriesFiles = (event: DragEvent) => Boolean(event.dataTransfer?.types.includes('Files'))

function onDragEnter(event: DragEvent) {
  if (!carriesFiles(event)) return
  event.preventDefault()
  if (inert.value) return
  dragDepth += 1
  dragover.value = true
}

function onDragOver(event: DragEvent) {
  if (!carriesFiles(event)) return
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = inert.value ? 'none' : 'copy'
}

function onDragLeave(event: DragEvent) {
  if (!carriesFiles(event) || inert.value) return
  // 在子元素之间移动也会触发 leave，用计数判断是否真的离开了上传区
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) dragover.value = false
}

function onDrop(event: DragEvent) {
  if (!carriesFiles(event)) return
  event.preventDefault()
  dragDepth = 0
  dragover.value = false
  if (inert.value) return
  if (props.multiple && event.dataTransfer) {
    // items 要在 drop 事件同步阶段取，异步读文件夹之前先拿到 entry
    void dropBatch(event.dataTransfer)
    return
  }
  const files = event.dataTransfer?.files
  if (!files || files.length === 0) return
  if (files.length > 1) {
    localError.value = '一次只能放一个文件'
    return
  }
  take(files[0])
}

async function remove() {
  if (inert.value) return
  localError.value = ''
  emit('update:modelValue', null)
  // 移除后焦点回到上传区，键盘用户不会丢失位置
  await nextTick()
  zoneEl.value?.focus()
}

defineExpose({ clearError: () => { localError.value = '' } })
</script>

<style scoped>
.stella-upload {
  width: 100%;
}

.stella-upload__folder {
  margin-top: var(--spacing-xs);
  padding: var(--spacing-xs) var(--spacing-sm);
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--color-primary-cyan);
  font: inherit;
  font-size: var(--font-size-small);
  cursor: pointer;
}

.stella-upload__folder:hover:not(:disabled) {
  text-decoration: underline;
}

.stella-upload__folder:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-upload__folder:disabled {
  cursor: not-allowed;
}

.stella-upload__zone,
.stella-upload__file {
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
  background: transparent;
  transition:
    border-color var(--transition-normal) var(--easing-ease-out),
    background-color var(--transition-normal) var(--easing-ease-out);
}

.stella-upload__zone {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--spacing-xs);
  padding: var(--spacing-xl) var(--spacing-lg);
  text-align: center;
  cursor: pointer;
}

.stella-upload__zone:hover,
.stella-upload.is-dragover .stella-upload__zone,
.stella-upload.is-dragover .stella-upload__file {
  border-color: var(--color-primary-cyan);
}

.stella-upload.is-dragover .stella-upload__zone,
.stella-upload.is-dragover .stella-upload__file {
  border-style: solid;
  background: var(--color-bg-hover);
}

.stella-upload__zone:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
  border-color: var(--color-primary-cyan);
}

.stella-upload.is-error .stella-upload__zone,
.stella-upload.is-error .stella-upload__file {
  border-color: var(--color-error);
}

.stella-upload.is-disabled .stella-upload__zone,
.stella-upload.is-disabled .stella-upload__file {
  cursor: not-allowed;
  opacity: 0.45;
}

.stella-upload.is-disabled .stella-upload__zone:hover {
  border-color: var(--color-border);
}

.stella-upload.is-loading .stella-upload__zone {
  cursor: progress;
}

.stella-upload__icon {
  font-size: var(--font-size-h3);
  color: var(--color-text-tertiary);
}

.stella-upload__hint {
  margin: 0;
  font-size: var(--font-size-body);
  color: var(--color-text-primary);
}

.stella-upload__limit {
  margin: 0;
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.stella-upload__file {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-sm) var(--spacing-md);
  border-style: solid;
  border-color: var(--color-border-light);
  background: var(--color-bg-tertiary);
}

.stella-upload__thumb {
  flex: none;
  width: var(--spacing-3xl);
  height: var(--spacing-3xl);
  border-radius: var(--radius-md);
  object-fit: cover;
  background: var(--color-bg-secondary);
}

.stella-upload__thumb.is-doc {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: var(--font-size-h3);
  color: var(--color-text-tertiary);
}

.stella-upload__meta {
  flex: 1;
  min-width: 0;
}

.stella-upload__name,
.stella-upload__size {
  margin: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.stella-upload__name {
  font-size: var(--font-size-body);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-primary);
}

.stella-upload__size {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.stella-upload__spinner {
  flex: none;
  font-size: var(--font-size-subhead);
  color: var(--color-text-tertiary);
}

.stella-upload__remove {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--button-height-sm);
  height: var(--button-height-sm);
  padding: 0;
  border: none;
  border-radius: var(--radius-full);
  background: transparent;
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
  cursor: pointer;
  transition:
    background-color var(--transition-normal) var(--easing-ease-out),
    color var(--transition-normal) var(--easing-ease-out);
}

.stella-upload__remove:hover {
  background: var(--color-bg-hover);
  color: var(--color-error);
}

.stella-upload__remove:focus-visible {
  outline: var(--focus-ring);
  outline-offset: 2px;
}

.stella-upload__remove:disabled {
  cursor: not-allowed;
  background: transparent;
  color: var(--color-text-secondary);
}

.stella-upload__input {
  display: none;
}

.stella-upload__error {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--font-size-small);
  color: var(--color-error);
}

.is-spinning {
  animation: stella-upload-spin 1s linear infinite;
}

@keyframes stella-upload-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .stella-upload__zone,
  .stella-upload__file,
  .stella-upload__remove {
    transition: none;
  }

  .is-spinning {
    animation: none;
  }
}
</style>
