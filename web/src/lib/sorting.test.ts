import { describe, expect, it } from 'vitest'
import {
  checkDraft,
  classifyTableRows,
  draftFromRules,
  emptyDraft,
  newCategory,
  pasteCategories,
  rulesFingerprint,
  type RulesDraft,
  type SortRules,
} from './sorting'

const draft = (categories: [string, string?][], patch: Partial<RulesDraft> = {}): RulesDraft => ({
  ...emptyDraft(),
  categories: categories.map(([name, description]) => newCategory(name, description)),
  ...patch,
})

describe('规则校验', () => {
  it('去空格、空说明记为 null，整行空白忽略', () => {
    const { rules } = checkDraft('classify', draft([[' 合同 ', ' '], ['']], { instructions: '  ', maxPages: '3' }))
    expect(rules).toEqual({ categories: [{ name: '合同', description: null }], instructions: null, max_pages: 3 })
    expect(checkDraft('split', draft([['合同']])).rules).toMatchObject({ allow_uncategorized: 'include' })
  })

  it('一个类别都没写时不能提交', () => {
    expect(checkDraft('classify', emptyDraft())).toMatchObject({ rules: null, empty: true, rowErrors: {} })
  })

  it('错误标在对应的行上', () => {
    const input = draft([['ABC'], ['ａｂｃ'], ['', '有说明'], ['长'.repeat(201)], ['发票', '说'.repeat(2001)]])
    const { rules, rowErrors } = checkDraft('classify', input)
    expect(rules).toBeNull()
    expect(input.categories.map((row) => rowErrors[row.key])).toEqual([undefined, '和上面的类别重名', '填上类别名称', '名称最多 200 个字', '说明最多 2000 个字'])
  })

  it('长度按字符数算', () => {
    expect(checkDraft('classify', draft([['𠮷'.repeat(200)]])).rules).not.toBeNull()
  })

  it('页数要是 1 以上的整数，拆分不看这一项；补充说明有上限', () => {
    for (const maxPages of ['0', '1.5', '-2']) expect(checkDraft('classify', draft([['合同']], { maxPages })).maxPagesError).toBeTruthy()
    expect(checkDraft('split', draft([['合同']], { maxPages: '0' })).rules).not.toBeNull()
    expect(checkDraft('split', draft([['合同']], { instructions: 'x'.repeat(5001) })).rules).toBeNull()
  })
})

describe('规则指纹', () => {
  const rules: SortRules = { categories: [{ name: '合同', description: null }], instructions: null }

  it('模板的规则填进编辑区再读出来，指纹不变', () => {
    const stored: SortRules = { ...rules, allow_uncategorized: 'omit' }
    expect(rulesFingerprint('split', checkDraft('split', draftFromRules(stored)).rules!)).toBe(rulesFingerprint('split', stored))
    expect(rulesFingerprint('classify', checkDraft('classify', draftFromRules(rules)).rules!)).toBe(rulesFingerprint('classify', rules))
  })

  it('任何一项改了指纹就变', () => {
    const base = rulesFingerprint('split', rules)
    expect(rulesFingerprint('split', { ...rules, instructions: '附件不切开' })).not.toBe(base)
    expect(rulesFingerprint('split', { ...rules, allow_uncategorized: 'forbid' })).not.toBe(base)
    expect(rulesFingerprint('split', { ...rules, categories: [{ name: '合同', description: '甲乙双方' }] })).not.toBe(base)
  })
})

describe('粘贴多行', () => {
  it('空名称框里粘几行就是几个类别，原有说明留在第一行', () => {
    const rows = [newCategory('', '说明'), newCategory('发票')]
    const next = pasteCategories(rows, rows[0].key, '合同\r\n\n 验收单 \n')!
    expect(next.map((row) => [row.name, row.description])).toEqual([['合同', '说明'], ['验收单', ''], ['发票', '']])
    expect(new Set(next.map((row) => row.key)).size).toBe(3)
  })

  it('单行或名称框已有字时照常粘贴', () => {
    const rows = [newCategory(), newCategory('发票')]
    expect(pasteCategories(rows, rows[0].key, '合同\n')).toBeNull()
    expect(pasteCategories(rows, rows[1].key, '甲\n乙')).toBeNull()
  })
})

describe('导出表格', () => {
  it('没有对上的类别写明', () => {
    expect(classifyTableRows([{ name: 'a.pdf', result: { category: null, confidence: 'low', reason: '看不出', source_pages: [1, 2], pages_read: 2, page_count: 2 } }])[1])
      .toEqual(['a.pdf', '没有对得上的类别', '低', '1、2', '看不出'])
  })
})
