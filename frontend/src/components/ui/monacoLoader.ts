/**
 * Monaco 的唯一入口，只由 StellaCodeEditor 动态 import，不进首屏包。
 * 只打包 yaml / json / plaintext（路线图依赖白名单的裁决）：
 * - edcore.main 是不含任何语言的编辑器本体（查找、折叠、标记悬浮等）
 * - yaml 只有语法高亮（basic-languages），校验以后端 validate 为准
 * - json 带自己的 worker；其余语言与对应 worker 都不引入
 */
import 'monaco-editor/esm/vs/editor/edcore.main'
import 'monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution'
import 'monaco-editor/esm/vs/language/json/monaco.contribution'
import * as monaco from 'monaco-editor/esm/vs/editor/editor.api'
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker'
import JsonWorker from 'monaco-editor/esm/vs/language/json/json.worker?worker'

self.MonacoEnvironment = {
  getWorker(_workerId: string, label: string) {
    return label === 'json' ? new JsonWorker() : new EditorWorker()
  }
}

export const STELLA_THEME = 'stella-light'

/** Monaco 只认 #RRGGBB / #RRGGBBAA；token 不是十六进制（rgba 等）时用兜底值 */
function token(name: string, fallback: string) {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return /^#[0-9a-f]{6}([0-9a-f]{2})?$/i.test(value) ? value : fallback
}

let themed = false

/** 主题基于 vs（浅色，主题 B），背景、行号、选区、光标映射到 Stella token（积木规范 §4.6） */
export function ensureTheme() {
  if (themed) return
  themed = true
  const surface = token('--color-bg-tertiary', '#fafaf9')
  const accent = token('--color-primary-cyan', '#0075de')
  monaco.editor.defineTheme(STELLA_THEME, {
    base: 'vs',
    inherit: true,
    rules: [
      { token: 'comment', foreground: token('--color-text-tertiary', '#5d5b54').slice(1) },
      { token: 'type', foreground: token('--color-primary-pressed', '#4534b3').slice(1) },
      { token: 'string', foreground: token('--color-success', '#15803d').slice(1) }
    ],
    colors: {
      'editor.background': surface,
      'editor.foreground': token('--color-text-primary', '#1a1a1a'),
      'editorLineNumber.foreground': token('--color-text-tertiary', '#5d5b54'),
      'editorLineNumber.activeForeground': token('--color-text-primary', '#1a1a1a'),
      'editorCursor.foreground': accent,
      'editor.selectionBackground': token('--color-primary-tint', '#eeebfc'),
      'editor.lineHighlightBackground': token('--color-bg-secondary', '#f6f5f4'),
      'editorGutter.background': surface,
      'editorWidget.background': token('--color-bg-primary', '#ffffff'),
      'editorError.foreground': token('--color-error', '#c92a2a'),
      'editorWarning.foreground': token('--color-warning', '#b45309'),
      focusBorder: accent
    }
  })
}

export { monaco }
