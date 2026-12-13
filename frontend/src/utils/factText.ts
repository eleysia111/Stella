/**
 * 知识事实的主语显示（V1.2.1 §3「跟着 K55 的小改」）。
 *
 * 抽取路径曾把缺省主语直接写成实体 id（`user`，或联系人的 entity_id），K55 迁移前的老数据里还留着。
 * 界面上不露 id：`user` 显示「你」；是当前查看的联系人或名录里认得的 id，显示名字；其余（已经是中文名字）原样显示。
 */
export function factSubjectText(
  subject: string,
  selected: { entityId: string; name: string } | null,
  nameOf: (entityId: string) => string | null
): string {
  const value = subject.trim()
  if (!value) return selected?.name ?? '—'
  if (value.toLowerCase() === 'user') return '你'
  if (selected && value === selected.entityId) return selected.name
  return nameOf(value) ?? value
}
