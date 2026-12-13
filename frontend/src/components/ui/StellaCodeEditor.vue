<template>
  <div class="stella-code-editor" :class="{ 'is-readonly': readonly }" :style="{ height }">
    <div v-if="loadError" class="stella-code-editor__state" role="alert">
      <p>编辑器没有加载出来：{{ loadError.message }}</p>
      <StellaButton size="sm" @click="load">重试</StellaButton>
    </div>
    <div v-else-if="!ready" class="stella-code-editor__state">
      <StellaSpinner show-label label="正在加载编辑器" />
    </div>
    <div ref="host" class="stella-code-editor__host" :class="{ 'is-hidden': !ready }" />
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import type * as Monaco from 'monaco-editor/esm/vs/editor/editor.api'
import StellaButton from './StellaButton.vue'
import StellaSpinner from './StellaSpinner.vue'

export interface StellaEditorMarker {
  line: number
  column?: number | null
  severity: 'error' | 'warning'
  message: string
}

/**
 * 代码 / YAML / 纯文本编辑器（积木规范 §4.6）。monaco-editor 按需异步加载，只打包 yaml / json / plaintext。
 * markers 直接接后端校验结果（行列从 1 开始）；没有行号的问题由页面在编辑器下方列出，不进这里。
 * 保存前仍然先走后端 validate，这里不做任何前端校验。
 */
const props = withDefaults(
  defineProps<{
    modelValue: string
    language?: 'yaml' | 'json' | 'plaintext'
    markers?: StellaEditorMarker[]
    readonly?: boolean
    height?: string
    ariaLabel?: string
  }>(),
  { language: 'plaintext', markers: () => [], readonly: false, height: '360px', ariaLabel: '编辑器' }
)

const emit = defineEmits<{ 'update:modelValue': [value: string] }>()

const MARKER_OWNER = 'stella-validate'

const host = ref<HTMLDivElement>()
const ready = ref(false)
const loadError = ref<Error | null>(null)
const editor = shallowRef<Monaco.editor.IStandaloneCodeEditor>()
let api: typeof Monaco | null = null
let disposed = false
/** 把外部值写进编辑器时不再回发 update，避免循环 */
let applying = false

function applyMarkers() {
  const model = editor.value?.getModel()
  if (!api || !model) return
  const lineCount = model.getLineCount()
  api.editor.setModelMarkers(
    model,
    MARKER_OWNER,
    props.markers.map(marker => {
      const line = Math.min(Math.max(1, marker.line), lineCount)
      const column = Math.max(1, marker.column ?? 1)
      return {
        startLineNumber: line,
        startColumn: column,
        endLineNumber: line,
        // 后端只给起点：标到行尾，保证看得见
        endColumn: Math.max(column + 1, model.getLineMaxColumn(line)),
        severity: marker.severity === 'warning' ? api!.MarkerSeverity.Warning : api!.MarkerSeverity.Error,
        message: marker.message
      }
    })
  )
}

async function load() {
  loadError.value = null
  try {
    const loader = await import('./monacoLoader')
    if (disposed || !host.value) return
    api = loader.monaco
    loader.ensureTheme()
    const fontFamily = getComputedStyle(document.documentElement).getPropertyValue('--font-family-mono').trim()
    const instance = loader.monaco.editor.create(host.value, {
      value: props.modelValue,
      language: props.language,
      theme: loader.STELLA_THEME,
      readOnly: props.readonly,
      ariaLabel: props.ariaLabel,
      automaticLayout: true,
      fontSize: 13,
      ...(fontFamily ? { fontFamily } : {}),
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      // 人设是成段的文字，折行阅读；YAML 保持原样便于对齐
      wordWrap: props.language === 'plaintext' ? 'on' : 'off',
      tabSize: 2,
      insertSpaces: true,
      renderWhitespace: 'boundary',
      padding: { top: 8, bottom: 8 }
    })
    // Monaco 在 Windows 上默认用 CRLF，会把保存的人设与 YAML 整份换成 CRLF；角色包文件统一用 LF
    instance.getModel()?.setEOL(loader.monaco.editor.EndOfLineSequence.LF)
    instance.onDidChangeModelContent(() => {
      if (!applying) emit('update:modelValue', instance.getValue())
    })
    editor.value = instance
    ready.value = true
    applyMarkers()
  } catch (error) {
    loadError.value = error instanceof Error ? error : new Error(String(error))
  }
}

watch(
  () => props.modelValue,
  value => {
    const instance = editor.value
    if (!instance || instance.getValue() === value) return
    applying = true
    instance.setValue(value)
    if (api) instance.getModel()?.setEOL(api.editor.EndOfLineSequence.LF)
    applying = false
    applyMarkers()
  }
)

watch(() => props.markers, applyMarkers, { deep: true })

watch(
  () => props.readonly,
  value => editor.value?.updateOptions({ readOnly: value })
)

watch(
  () => props.language,
  value => {
    const model = editor.value?.getModel()
    if (api && model) api.editor.setModelLanguage(model, value)
    editor.value?.updateOptions({ wordWrap: value === 'plaintext' ? 'on' : 'off' })
  }
)

/** 可撤销的编辑：AI 候选「替换全文」「插入到光标处」走这里，Ctrl+Z 能回去 */
function edit(range: Monaco.IRange, text: string) {
  const instance = editor.value
  if (!instance) return
  instance.pushUndoStop()
  instance.executeEdits('stella', [{ range, text, forceMoveMarkers: true }])
  instance.pushUndoStop()
  instance.focus()
}

function replaceAll(text: string) {
  const model = editor.value?.getModel()
  if (model) edit(model.getFullModelRange(), text)
}

function insertAtCursor(text: string) {
  const selection = editor.value?.getSelection()
  if (selection) edit(selection, text)
}

function revealLine(line: number, column = 1) {
  const instance = editor.value
  if (!instance) return
  instance.revealLineInCenter(line)
  instance.setPosition({ lineNumber: line, column })
  instance.focus()
}

onMounted(load)

onBeforeUnmount(() => {
  disposed = true
  editor.value?.getModel()?.dispose()
  editor.value?.dispose()
})

defineExpose({ replaceAll, insertAtCursor, revealLine, focus: () => editor.value?.focus() })
</script>

<style scoped>
.stella-code-editor {
  position: relative;
  overflow: hidden;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-bg-primary);
  transition: border-color var(--transition-fast) var(--easing-ease-out);
}

.stella-code-editor:focus-within {
  border-color: var(--color-primary-cyan);
}

.stella-code-editor.is-readonly {
  border-style: dashed;
}

.stella-code-editor__host {
  width: 100%;
  height: 100%;
}

.stella-code-editor__host.is-hidden {
  visibility: hidden;
}

.stella-code-editor__state {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-sm);
  font-size: var(--font-size-body);
  color: var(--color-text-secondary);
}

.stella-code-editor__state p {
  margin: 0;
}
</style>
