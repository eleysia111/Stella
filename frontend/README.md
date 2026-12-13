# 🌟 Stella Frontend - Vue 3 + TypeScript

Stella Desktop Manager 的前端应用，使用现代化的 Vue 3 + TypeScript 技术栈。

## 🚀 快速开始

### 前置要求

- Node.js 18+
- npm 9+ 或 yarn 3+

### 安装依赖

```bash
npm install
```

### 启动开发服务器

```bash
npm run dev
```

应用将启动在 `http://localhost:5173`

### 构建生产版本

```bash
npm run build
```

### 类型检查

```bash
npm run type-check
```

### 预览构建结果

```bash
npm run preview
```

## 📁 项目结构

```
src/
├── components/          # Vue 组件
│   └── common/          # 通用组件（Sidebar、Header）
├── views/               # 页面组件
│   ├── Home.vue        # 首页
│   ├── Settings.vue    # 设置
│   ├── Memory.vue      # 记忆
│   ├── Contacts.vue    # 联系人
│   ├── Role.vue        # 角色
│   ├── Diagnostics.vue # 诊断
│   └── NotFound.vue    # 404
├── router/              # 路由配置
├── api/                 # API 服务
│   ├── client.ts       # Axios 客户端
│   ├── endpoints.ts    # 端点定义
│   └── status.ts       # 状态 API 服务
├── stores/              # Pinia 状态管理
│   ├── app.ts          # 应用全局状态
│   └── system.ts       # 系统状态
├── styles/              # 全局样式
│   ├── variables.css   # CSS 变量系统
│   └── main.css        # 全局样式
├── assets/              # 静态资源
│   └── images/         # 美术资源
├── types/               # TypeScript 类型定义
├── utils/               # 工具函数
├── App.vue             # 根组件
└── main.ts             # 应用入口
```

## 🔌 API 集成

后端 API 运行在 `http://localhost:8765/api`

### 启动后端服务

```bash
cd D:\project\backend
python -m app
```

### API 端点示例

- `GET /api/v1/status/health` - 系统健康检查
- `GET /api/v1/status/stats` - 系统统计数据
- `GET /api/v1/memory` - 获取记忆列表
- `POST /api/v1/settings` - 保存设置

详细 API 文档见 `AGENTS.md`

## 🎨 设计系统

### CSS 变量

所有 UI 样式通过 CSS 变量管理，支持深色/浅色模式切换。

主要变量包括：
- 色彩系统（背景、主题色、文字、状态）
- 排版规范（字体、字级、行高）
- 间距系统（8px 基数）
- 动画规范（速度、缓动函数）

详见 `src/styles/variables.css`

### Element Plus 集成

使用 Element Plus 组件库，已集成到项目中。

常用组件：
- `ElButton`、`ElCard`、`ElInput`
- `ElTable`、`ElPagination`
- `ElForm`、`ElDialog`
- `ElIcon`、`ElTag`

## 🗂️ 状态管理（Pinia）

### 应用状态 (app.ts)

```typescript
import { useAppStore } from '@/stores/app'

const app = useAppStore()
app.setLoading(true)
```

### 系统状态 (system.ts)

```typescript
import { useSystemStore } from '@/stores/system'

const system = useSystemStore()
await system.refresh()
console.log(system.health)
```

## 🔗 路由导航

### 页面路由

- `/` - 首页
- `/settings` - 系统设置
- `/memory` - 记忆管理
- `/contacts` - 联系人管理
- `/role` - 角色设置
- `/diagnostics` - 诊断工具

### 程序化导航

```typescript
import { useRouter } from 'vue-router'

const router = useRouter()
router.push('/settings')
```

## 🌐 HTTP 通信

### 使用 API 客户端

```typescript
import { apiClient } from '@/api/client'

// GET 请求
const data = await apiClient.get('/v1/status/health')

// POST 请求
const result = await apiClient.post('/v1/memory', { title: '新记忆' })

// PUT 请求
const updated = await apiClient.put('/v1/memory/123', { title: '更新' })

// DELETE 请求
await apiClient.delete('/v1/memory/123')
```

### API 端点定义

所有端点定义在 `src/api/endpoints.ts` 中，便于集中管理：

```typescript
import { API_ENDPOINTS } from '@/api/endpoints'

const url = API_ENDPOINTS.memoryList
```

## 📱 响应式设计

项目使用 Grid 和 Flexbox 实现响应式设计，支持：
- 桌面端（1400px+）
- 平板端（768px - 1400px）
- 移动端（< 768px）

## 🧪 开发工具

### TypeScript

完整的类型支持，提升代码质量和开发效率。

### Vite

快速的开发服务器和构建工具，支持：
- HMR（Hot Module Reload）热重载
- 自动 API 代理
- 优化的生产构建

### Vue DevTools

支持 Vue 3 DevTools 浏览器扩展，便于调试。

## 📚 文档

- [设计系统](../DESIGN.md) - 完整的设计规范
- [API 文档](../AGENTS.md) - 后端 API 规范
- [开发计划](../前端开发计划.md) - 项目开发路线

## 🤝 贡献指南

1. 创建功能分支
2. 提交更改
3. 推送到仓库
4. 创建 Pull Request

## 📝 许可证

MIT

## 🎉 开始开发

现在可以开始开发了！

```bash
npm install
npm run dev
```

访问 `http://localhost:5173` 即可看到应用运行。

---

**项目状态**: 🟢 **开发中**  
**最后更新**: 2026-10-25
