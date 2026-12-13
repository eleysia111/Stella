import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'

import App from './App.vue'
import router from './router'
import { useRoleContextStore } from '@/stores/roleContext'
import { installDropGuard } from '@/utils/dropGuard'
import '@/styles/main.css'
import '@/styles/element-overrides.css'

const app = createApp(App)
const pinia = createPinia()

app.use(pinia)
app.use(router)
app.use(ElementPlus)

// 恢复开发者面板里选择的 role context（仅当前标签页），并同步到 service 层。
// 正式运行时查看中的角色由 Tauri 宿主绑定（D24 起没有范围）。
useRoleContextStore(pinia).restore()

// 文件没拖到上传区时不让窗口被导航到文件（G12，配合 tauri.conf.json 的 dragDropEnabled: false）
installDropGuard()

app.mount('#app')
