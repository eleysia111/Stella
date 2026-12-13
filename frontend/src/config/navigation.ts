import type { Component } from 'vue'
import { ChatDotRound, Clock, Collection, Connection, Grid, House, Monitor, Odometer, Reading, Setting, User } from '@element-plus/icons-vue'

/**
 * 侧栏导航与页面标题的唯一来源（规划 docs/STELLA-PHASE-3-AUDIT-AND-PLAN.md §4）。
 *
 * 只登记已经有路由的页面。某一组没有任何条目时整组不渲染。
 * 角色库与供应商中心原先只在 fixture 模式下露出（返工文档 §3.2）；F13 联调通过后正式开放，开关已移除。
 */

export interface NavItem {
  path: string
  label: string
  icon: Component
}

export interface NavGroup {
  key: 'companion' | 'roles' | 'system'
  label: string
  items: NavItem[]
}

export const HOME_NAV: NavItem = { path: '/', label: '控制台', icon: Odometer }

export const NAV_GROUPS: NavGroup[] = [
  {
    key: 'companion',
    label: '伴侣',
    items: [
      { path: '/companion/overview', label: '伴侣主页', icon: House },
      { path: '/companion/memory', label: '角色记忆', icon: Clock },
      { path: '/companion/social', label: '角色社交', icon: User },
      { path: '/companion/cognition', label: '角色认知', icon: Grid },
      { path: '/companion/surfing', label: '她在看什么', icon: Reading }
    ]
  },
  {
    key: 'roles',
    label: '角色',
    items: [{ path: '/roles', label: '角色库', icon: Collection }]
  },
  {
    key: 'system',
    label: '系统',
    items: [
      { path: '/providers', label: '供应商', icon: Connection },
      { path: '/channels/wechat', label: '微信渠道', icon: ChatDotRound },
      { path: '/settings', label: '设置', icon: Setting },
      { path: '/diagnostics', label: '诊断与日志', icon: Monitor }
    ]
  }
]

/** 当前路由对应的导航项：首页精确匹配，其余按最长前缀匹配（子页面高亮父项） */
export function activeNavItem(path: string): NavItem | null {
  if (path === '/') return HOME_NAV
  let best: NavItem | null = null
  for (const item of NAV_GROUPS.flatMap(group => group.items)) {
    if ((path === item.path || path.startsWith(`${item.path}/`)) && item.path.length > (best?.path.length ?? 0)) {
      best = item
    }
  }
  return best
}
