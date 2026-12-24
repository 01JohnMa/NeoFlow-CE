/** 分类和拆分的规则与结果：类型、编辑中的草稿、提交前校验。上限与后端一致。 */

export type SortKind = 'classify' | 'split'
export type Uncategorized = 'include' | 'forbid' | 'omit'
export type Confidence = 'high' | 'medium' | 'low'

export const SORT_LABELS = { classify: '分类', split: '拆分' } as const
export const CONFIDENCE_LABELS: Record<Confidence, string> = { high: '高', medium: '中', low: '低' }

export interface Category {
  name: string
  description: string | null
}

export interface SortRules {
  categories: Category[]
  instructions: string | null
  /** 只有分类有。 */
  max_pages?: number | null
  /** 只有拆分有。 */
  allow_uncategorized?: Uncategorized
}

export interface ClassifyResult {
  category: string | null
  confidence: Confidence
  reason: string
  source_pages: number[]
  pages_read: number
  page_count: number
}

export interface Segment {
  category: string | null
  start_page: number
  end_page: number
  confidence: Confidence
}

export interface SplitResult {
  page_count: number
  segments: Segment[]
  omitted_pages: number[]
}

export interface DraftCategory {
  key: string
  name: string
  description: string
}

export interface RulesDraft {
  categories: DraftCategory[]
  instructions: string
  maxPages: string
  uncategorized: Uncategorized
}

const NAME_MAX = 200
const DESCRIPTION_MAX = 2000
const INSTRUCTIONS_MAX = 5000

let sequence = 0
export const newCategory = (name = '', description = ''): DraftCategory => ({ key: `category-${++sequence}`, name, description })

export const emptyDraft = (): RulesDraft => ({ categories: [newCategory()], instructions: '', maxPages: '', uncategorized: 'include' })

export function draftFromRules(rules: SortRules): RulesDraft {
  const categories = rules.categories.map((item) => newCategory(item.name, item.description ?? ''))
  return {
    categories: categories.length ? categories : [newCategory()],
    instructions: rules.instructions ?? '',
    maxPages: rules.max_pages ? String(rules.max_pages) : '',
    uncategorized: rules.allow_uncategorized ?? 'include',
  }
}

// 后端按字符数（不是 UTF-16 单元）算长度
const length = (text: string) => [...text].length

export interface DraftCheck {
  /** 能提交时的规则；一个类别都没写或有错时为 null。 */
  rules: SortRules | null
  /** 按行的 key 记错误。 */
  rowErrors: Record<string, string>
  instructionsError?: string
  maxPagesError?: string
  empty: boolean
}

export function checkDraft(kind: SortKind, draft: RulesDraft): DraftCheck {
  const rowErrors: Record<string, string> = {}
  const categories: Category[] = []
  const seen = new Set<string>()
  for (const row of draft.categories) {
    const name = row.name.trim()
    const description = row.description.trim()
    // 整行没填的忽略，多按一次“添加”不挡提交
    if (!name && !description) continue
    // 近似后端的 NFKC + casefold
    const folded = name.normalize('NFKC').toUpperCase().toLowerCase()
    if (!name) rowErrors[row.key] = '填上类别名称'
    else if (length(name) > NAME_MAX) rowErrors[row.key] = `名称最多 ${NAME_MAX} 个字`
    else if (seen.has(folded)) rowErrors[row.key] = '和上面的类别重名'
    else if (length(description) > DESCRIPTION_MAX) rowErrors[row.key] = `说明最多 ${DESCRIPTION_MAX} 个字`
    seen.add(folded)
    categories.push({ name, description: description || null })
  }
  const instructions = draft.instructions.trim()
  const instructionsError = length(instructions) > INSTRUCTIONS_MAX ? `补充说明最多 ${INSTRUCTIONS_MAX} 个字` : undefined
  const pages = draft.maxPages.trim()
  const maxPagesError = kind === 'classify' && pages && !(/^\d+$/.test(pages) && Number(pages) >= 1) ? '填 1 以上的整数' : undefined
  const empty = categories.length === 0
  const valid = !empty && !Object.keys(rowErrors).length && !instructionsError && !maxPagesError
  const base = { categories, instructions: instructions || null }
  return {
    rules: !valid ? null : kind === 'classify' ? { ...base, max_pages: pages ? Number(pages) : null } : { ...base, allow_uncategorized: draft.uncategorized },
    rowErrors,
    instructionsError,
    maxPagesError,
    empty,
  }
}

/** 同样的规则给出同一个字符串，用来认出“这份已经按这套规则做过”和“模板没改过”。 */
export function rulesFingerprint(kind: SortKind, rules: SortRules): string {
  return JSON.stringify([
    kind,
    rules.categories.map((item) => [item.name, item.description || '']),
    rules.instructions || '',
    kind === 'classify' ? rules.max_pages ?? null : rules.allow_uncategorized ?? 'include',
  ])
}

/** 往空的名称框里粘多行：一行一个类别。不是多行就返回 null，照常粘贴。 */
export function pasteCategories(categories: DraftCategory[], key: string, text: string): DraftCategory[] | null {
  const index = categories.findIndex((row) => row.key === key)
  if (index < 0 || categories[index].name) return null
  const names = text.split(/\r\n|\r|\n/).map((line) => line.trim()).filter(Boolean)
  if (names.length < 2) return null
  return [
    ...categories.slice(0, index),
    { ...categories[index], name: names[0] },
    ...names.slice(1).map((name) => newCategory(name)),
    ...categories.slice(index + 1),
  ]
}

export function pagesText(start: number, end: number): string {
  return start === end ? `第 ${start} 页` : `第 ${start}–${end} 页`
}

export function classifyTableRows(items: { name: string; result: ClassifyResult }[]): string[][] {
  return [
    ['文件', '类别', '把握', '依据页', '理由'],
    ...items.map(({ name, result }) => [
      name,
      result.category ?? '没有对得上的类别',
      CONFIDENCE_LABELS[result.confidence],
      result.source_pages.join('、'),
      result.reason,
    ]),
  ]
}
