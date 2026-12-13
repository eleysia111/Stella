/**
 * 笔记本章级问题码的短标签（用于「要补齐：……」一行）。
 * 问题的完整说明用后端 issues[].message（白名单文案），这里只给码一个能读的名字，未登记的原样显示。
 */
const LABELS: Record<string, string> = {
  IDENTITY_REQUIRED: '她是谁',
  AVATAR_REQUIRED: '头像',
  EVIDENCE_REQUIRED: '缺少来源',
  EVIDENCE_INVALID: '来源对不上',
  TIME_AMBIGUOUS: '时间不明确',
  TIME_FORMAT_UNSUPPORTED: '时间格式不支持',
  SLOT_MAPPING_AMBIGUOUS: '时段跨越原有安排',
  HOLIDAY_CALENDAR_REQUIRED: '缺少假期日期',
  LUNAR_DATE_UNSUPPORTED: '农历日期',
  PLACE_REFERENCE_MISSING: '缺少地点',
  PERSON_REFERENCE_MISSING: '缺少人物',
  SOURCE_SECTION_UNMAPPABLE: '需要高级编辑'
}

export function issueLabel(code: string): string {
  return LABELS[code] ?? code
}
