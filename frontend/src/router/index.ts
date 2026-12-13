import { createRouter, createWebHistory, RouteRecordRaw } from 'vue-router'
import { useSystemStore } from '@/stores/system'

const routes: RouteRecordRaw[] = [
  {
    path: '/welcome',
    name: 'Welcome',
    component: () => import('@/views/Welcome.vue'),
    meta: { title: 'Stella - 欢迎', setupAllowed: true }
  },
  {
    path: '/',
    name: 'Home',
    component: () => import('@/views/Home.vue'),
    meta: { title: 'Stella - 控制台首页' }
  },
  {
    path: '/companion',
    name: 'Companion',
    redirect: '/companion/overview',
    meta: { title: 'Stella - 伴侣工作台' },
    children: [
      {
        path: 'overview',
        name: 'CompanionOverview',
        component: () => import('@/views/Role.vue'),
        meta: { title: 'Stella - 伴侣主页' }
      },
      {
        path: 'memory',
        name: 'CompanionMemory',
        component: () => import('@/views/Memory.vue'),
        meta: { title: 'Stella - 角色记忆' }
      },
      {
        path: 'social',
        name: 'CompanionSocial',
        component: () => import('@/views/Contacts.vue'),
        meta: { title: 'Stella - 角色社交' }
      },
      {
        path: 'cognition',
        name: 'CompanionCognition',
        component: () => import('@/views/Cognition.vue'),
        meta: { title: 'Stella - 角色认知' }
      },
      {
        path: 'surfing',
        name: 'CompanionSurfing',
        component: () => import('@/views/Surfing.vue'),
        meta: { title: 'Stella - 她在看什么' }
      }
    ]
  },
  {
    path: '/settings',
    name: 'Settings',
    component: () => import('@/views/Settings.vue'),
    meta: { title: 'Stella - 系统设置', setupAllowed: true },
    // 供应商从设置页的 Tab 升级为独立页（规划 §4）；旧链接 ?tab=providers 转过去
    beforeEnter: to => (to.query.tab === 'providers' ? { path: '/providers' } : true)
  },
  {
    path: '/providers',
    name: 'Providers',
    component: () => import('@/views/Providers.vue'),
    meta: { title: 'Stella - 供应商', setupAllowed: true }
  },
  {
    path: '/roles',
    name: 'RoleLibrary',
    component: () => import('@/views/RoleLibrary.vue'),
    meta: { title: 'Stella - 角色库' }
  },
  {
    path: '/roles/new',
    name: 'RoleWizard',
    component: () => import('@/views/RoleWizard.vue'),
    meta: { title: 'Stella - 新建角色', setupAllowed: true }
  },
  {
    path: '/roles/:roleId/generate',
    name: 'RoleGeneration',
    component: () => import('@/views/RoleGeneration.vue'),
    meta: { title: 'Stella - 角色生成链', setupAllowed: true }
  },
  {
    path: '/roles/:roleId/studio',
    name: 'RoleStudio',
    component: () => import('@/views/RoleStudio.vue'),
    meta: { title: 'Stella - 角色工作室', setupAllowed: true }
  },
  {
    path: '/channels/wechat',
    name: 'WechatChannel',
    component: () => import('@/views/Channels.vue'),
    meta: { title: 'Stella - 微信渠道' }
  },
  {
    path: '/channels/wechat/setup',
    name: 'WechatSetup',
    component: () => import('@/views/ChannelSetup.vue'),
    meta: { title: 'Stella - 连接微信' }
  },
  {
    path: '/diagnostics',
    name: 'Diagnostics',
    component: () => import('@/views/Diagnostics.vue'),
    meta: { title: 'Stella - 运维诊断', setupAllowed: true }
  },
  // 积木展厅只在 dev server 下注册，生产构建里不存在（积木规范 §9）
  ...(import.meta.env.DEV
    ? [
        {
          path: '/dev/bricks',
          name: 'DevBricks',
          component: () => import('@/views/dev/BricksGallery.vue'),
          meta: { title: 'Stella - 积木展厅' }
        } satisfies RouteRecordRaw
      ]
    : []),
  // 兼容旧路由
  {
    path: '/role',
    redirect: '/companion/overview'
  },
  {
    path: '/memory',
    redirect: '/companion/memory'
  },
  {
    path: '/contacts',
    redirect: '/companion/social'
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'NotFound',
    component: () => import('@/views/NotFound.vue'),
    meta: { title: '404 - 页面未找到' }
  }
]

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes
})

router.beforeEach(async to => {
  const system = useSystemStore()
  // 只在还没取到状态时取一次；导入或新建启用后由页面自己刷新状态，不必每次跳转都请求
  if (!system.state) await system.fetchState()
  if (system.setupRequired && to.path !== '/welcome' && to.meta.setupAllowed !== true) return '/welcome'
  if (!system.setupRequired && to.path === '/welcome') return '/'
  return true
})

// 设置页面标题
router.afterEach((to) => {
  document.title = (to.meta.title as string) || 'Stella Desktop Manager'
})

export default router
