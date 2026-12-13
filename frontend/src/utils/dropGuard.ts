/**
 * 窗口级文件拖放防护（v1.1.2 G12）。
 *
 * Tauri 主窗口关掉了 `dragDropEnabled`，拖放交给网页处理。没落在上传区（`StellaUpload`）的文件，
 * WebView 默认会把窗口导航到那个文件，整个应用被替换掉。这里在 window 上兜底：
 * 只处理带文件的拖放，上传区已经 `preventDefault` 的事件不再干预；其余位置显示「不可放下」并吞掉 drop。
 * 拖动文字（输入框之间）不带 `Files`，不受影响。
 */
const carriesFiles = (event: DragEvent) => Boolean(event.dataTransfer?.types.includes('Files'))

function onDragOver(event: DragEvent) {
  if (!carriesFiles(event) || event.defaultPrevented) return
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'none'
}

function onDrop(event: DragEvent) {
  if (!carriesFiles(event) || event.defaultPrevented) return
  event.preventDefault()
}

export function installDropGuard(target: Window = window) {
  target.addEventListener('dragover', onDragOver)
  target.addEventListener('drop', onDrop)
  return () => {
    target.removeEventListener('dragover', onDragOver)
    target.removeEventListener('drop', onDrop)
  }
}
