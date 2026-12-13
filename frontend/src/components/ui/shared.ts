import type { Component } from 'vue'

/** 积木公用类型与常量。积木只读 CSS 变量，不在这里放颜色值。 */

export type StellaSize = 'sm' | 'md' | 'lg'

/** 积木尺寸 → Element 尺寸。按钮高度由 StellaButton 改为 24 / 34 / 40px（DESIGN.md §5.1） */
export const ELEMENT_SIZE = { sm: 'small', md: 'default', lg: 'large' } as const

/**
 * primary：实心紫玻璃，每屏最多一个；secondary：紫色边框玻璃；
 * assist：冰蓝边框玻璃，只给诊断、日志、复制这类辅助操作（DESIGN.md §5.1）
 */
export type StellaButtonVariant = 'primary' | 'secondary' | 'assist' | 'ghost' | 'danger' | 'text'

/** `@element-plus/icons-vue` 的图标组件 */
export type StellaIcon = Component

export type StellaOptionValue = string | number | boolean

export interface StellaOption {
  label: string
  value: StellaOptionValue
  disabled?: boolean
}

export type StellaLayer = 'episodic' | 'semantic' | 'core_profile' | 'event' | 'belief' | 'procedural'

export type StellaStatus = 'success' | 'warning' | 'error' | 'info'
