/**
 * 第 9 步「AI 润色」（D14）的提示文字。
 *
 * 后端 422 GENERATION_PERSON_INVENTED 的 issues[].field 指向润色候选里的 `people[i].name` / `people[i].relation` /
 * `people[i].traits[j]`；候选本身没下发（被拒了），所以按序号对回编辑区里用户写的人——润色不改顺序，
 * 对不上的（序号超出）只说「第 i 个人」。
 */

export const POLISH_BLOCKED = '先写下身边的人，AI 只帮你整理措辞，不会编造'

interface IssueLike {
  field: string
}

interface PersonLike {
  name: string
}

const PERSON_FIELD = /^people\[(\d+)\](?:\.(name|relation|traits)(?:\[(\d+)\])?)?$/

export function describeInvented(issues: readonly IssueLike[], people: readonly PersonLike[]): string[] {
  return issues.map(issue => {
    const match = PERSON_FIELD.exec(issue.field)
    if (!match) return 'AI 润色时加了你没写过的内容，这次没有采用。'
    const index = Number(match[1])
    const person = people[index]
    const who = person ? `第 ${index + 1} 个人「${person.name}」` : `第 ${index + 1} 个人`
    switch (match[2]) {
      case 'name':
        return person ? `${who}的名字被 AI 改了，名字要照你写的。` : `AI 多写了${who}，你没写过这个人。`
      case 'relation':
        return `${who}的关系超出了你写的内容。`
      case 'traits':
        return match[3] === undefined ? `${who}的特点超出了你写的内容。` : `${who}的第 ${Number(match[3]) + 1} 条特点超出了你写的内容。`
      default:
        return `${who}有超出你写的内容。`
    }
  })
}
