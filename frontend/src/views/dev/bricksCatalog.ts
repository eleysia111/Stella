/** 展厅目录：按积木规范 §4 分类，只列已交付的积木。 */
export const STATES = ['default', 'hover', 'focus', 'disabled', 'loading', 'error', 'empty'] as const

export type BrickState = (typeof STATES)[number]

export const BRICK_GROUPS = [
  { title: '操作', bricks: ['StellaButton', 'StellaIconButton'] },
  {
    title: '表单',
    bricks: [
      'StellaInput',
      'StellaTextarea',
      'StellaSearchInput',
      'StellaSelect',
      'StellaDatePicker',
      'StellaInputNumber',
      'StellaSwitch',
      'StellaCheckbox',
      'StellaRadioGroup',
      'StellaSegmented',
      'StellaSlider',
      'StellaUpload',
      'StellaCodeEditor'
    ]
  },
  { title: '容器与导航', bricks: ['StellaGlassCard', 'StellaTabs', 'StellaCollapse', 'StellaSteps'] },
  { title: '数据展示', bricks: ['StellaBadge', 'StellaStatusLight', 'StellaKeyValue', 'StellaCodeBlock', 'StellaTable', 'StellaPagination'] },
  {
    title: '反馈',
    bricks: [
      'StellaEmpty',
      'StellaTooltip',
      'StellaPopover',
      'StellaDropdown',
      'StellaPopconfirm',
      'StellaAlert',
      'StellaInlineError',
      'StellaSkeleton',
      'StellaSpinner',
      'StellaProgress',
      'StellaSpeechBubble',
      'StellaChecklist'
    ]
  }
] as const

export type BrickName = (typeof BRICK_GROUPS)[number]['bricks'][number]

/** P1 积木由 BrickSample.vue 渲染，其余由 BrickSampleP3.vue 渲染 */
export const P1_BRICKS: readonly BrickName[] = [
  'StellaButton',
  'StellaIconButton',
  'StellaInput',
  'StellaTextarea',
  'StellaSearchInput',
  'StellaSelect',
  'StellaDatePicker',
  'StellaInputNumber',
  'StellaGlassCard',
  'StellaBadge',
  'StellaEmpty'
]
