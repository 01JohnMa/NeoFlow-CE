import { describe, expect, it, vi } from 'vitest'
import { reviewFormFields } from '@/services/review'
import { reviewCallSnippets } from './callSnippets'
import {
  appendChecks, calculationText, canAnnotate, checkReviewDraft, draftFromReviewRules, emptyReviewDraft, filterChecks, headline, missingLabels,
  newCheck, orderChecks, ownChecks, pasteChecks, resultSummary, reviewDocuments, reviewMode, reviewTableRows, reviewTableRowsByFile,
  restoredLabels, separateTargets, shortNames, suggestLabels, unreadNotice, unsavedDraft, type CheckResult, type Decisions,
} from './review'
import { dispositionFileName, toCsv } from './resultExport'

vi.mock('@/services/api', () => ({ default: {}, api: {} }))

const check = (name: string, status: CheckResult['status'], severity: CheckResult['severity'] = 'medium'): CheckResult => ({
  name, requirement: null, severity, status, confidence: 'high', conclusion: `${name}的结论`, evidence: [], issues: [], calculations: [],
})
const decided = (status: Decisions[string]['status']) => ({ status, note: null, decided_by_name: '王工', decided_at: '2026-12-01T00:00:00Z' })

describe('结果排序和计数', () => {
  const checks = [check('甲', 'pass'), check('乙', 'undetermined'), check('丙', 'fail', 'low'), check('丁', 'fail', 'high'), check('戊', 'not_found'), check('己', 'not_applicable')]

  it('不符合、没提到、无法判断在前，严重的先', () => {
    expect(orderChecks(checks, {}).map((item) => item.check.name)).toEqual(['丁', '丙', '戊', '乙', '甲', '己'])
    expect(headline(orderChecks(checks, {}))).toBe('6 条里有 2 条不符合，1 条没提到，1 条无法判断')
  })

  it('有人工结论时按人工结论计数和筛选', () => {
    const items = orderChecks(checks, { '3': decided('pass'), '1': decided('not_applicable') })
    expect(filterChecks(items, 'attention').map((item) => item.check.name)).toEqual(['丙', '戊'])
    expect(filterChecks(items, 'pass').map((item) => item.checkNo)).toEqual([3, 0])
    expect(headline(items)).toBe('6 条里有 1 条不符合，1 条没提到；还有 2 条没确认')
  })

  it('全部符合、部分不适用时的说法', () => {
    expect(headline(orderChecks([check('甲', 'pass'), check('乙', 'pass')], {}))).toBe('2 条都符合')
    expect(headline(orderChecks([check('甲', 'pass'), check('乙', 'not_applicable')], {}))).toBe('2 条里 1 条符合，1 条不适用')
  })
})

describe('审核点草稿', () => {
  it('空行忽略；有要求没名称、重名时不能提交', () => {
    expect(checkReviewDraft(emptyReviewDraft())).toMatchObject({ rules: null, empty: true })
    const draft = { ...emptyReviewDraft(), checks: [newCheck('A', '', 'high'), newCheck(), newCheck('ａ'), newCheck('', '要写清')] }
    const result = checkReviewDraft(draft)
    expect(result.rules).toBeNull()
    expect(Object.values(result.rowErrors)).toEqual(['和上面的审核点重名', '填上审核点名称'])
  })

  it('往返保留要求、严重程度和文档身份', () => {
    const rules = { checks: [{ name: '甲', requirement: '要一致', severity: 'low' as const }], instructions: null, document_labels: ['发票'] }
    expect(checkReviewDraft(draftFromReviewRules(rules)).rules).toEqual(rules)
  })

  it('往空名称框粘多行，一行一条', () => {
    const row = newCheck()
    expect(pasteChecks([row], row.key, '甲\n\n乙\n')?.map((item) => item.name)).toEqual(['甲', '乙'])
    expect(pasteChecks([row], row.key, '一行')).toBeNull()
  })

  it('说出清单里还缺哪种文档', () => {
    const documents = reviewDocuments(['a', 'b'], { a: ' 发票 ' })
    expect(documents).toEqual([{ documentId: 'a', label: '发票' }, { documentId: 'b', label: null }])
    expect(missingLabels(['发票', '收货单'], documents)).toEqual(['收货单'])
  })
})

describe('每份文档是什么', () => {
  it('文件名写着的先填上，填过或清空过的不动', () => {
    const files = [{ documentId: 'a', name: '发票 001.pdf' }, { documentId: 'b', name: '收货单.pdf' }, { documentId: 'c', name: '扫描件.pdf' }, { name: '发票 2.pdf' }]
    expect(suggestLabels(files, ['发票', '收货单'], { b: '' })).toEqual({ a: '发票', b: '' })
    expect(suggestLabels([{ documentId: 'a', name: '发票和收货单.pdf' }], ['发票', '收货单'], {})).toEqual({})
  })

  it('引文后面用身份称呼，重名时带文件名', () => {
    const document = (document_id: string, label: string | null) => ({ document_id, display_name: `${document_id}.pdf`, label })
    expect(shortNames([document('a', '订单'), document('b', '发票'), document('c', '发票'), document('d', null)]))
      .toEqual({ a: '订单', b: '发票（b.pdf）', c: '发票（c.pdf）', d: 'd.pdf' })
  })
})

describe('导出和调用代码', () => {
  it('表格带人工结论和依据，公式开头的格子转义', () => {
    const failed: CheckResult = {
      ...check('=总价', 'fail', 'high'),
      issues: [{ description: '金额不一致', suggestion: '改成 100', evidence: [{ document_id: 'a', page: 2, quote: '总价 90', box: null }] }],
    }
    const rows = reviewTableRows([failed], { '0': { ...decided('pass'), note: '已核对' } }, { a: '发票.pdf' })
    expect(rows[1]).toEqual(['=总价', '', '高', '不符合', '符合', '已核对', '=总价的结论\n金额不一致', '发票.pdf 第2页「总价 90」', '改成 100', ''])
    expect(toCsv(rows)).toContain("'=总价")
  })

  it('计算写成一行', () => {
    expect(calculationText({ about: '合计', left: '1200 + 300', op: '=', right: '1500', holds: true })).toBe('合计：1200 + 300 = 1500，成立')
    expect(calculationText({ about: null, left: '2', op: '>=', right: '3', holds: false })).toBe('2 ≥ 3，不成立')
  })

  it('模板只传编码；直接写的把审核点和身份带上', () => {
    const documents = reviewDocuments(['a', 'b'], { b: '发票' })
    expect(reviewFormFields({ templateCode: 't' }, documents)).toEqual({ template_code: 't', labels: '[null,"发票"]' })
    const fields = reviewFormFields({ rules: { checks: [{ name: "甲'", requirement: null, severity: 'medium' }], instructions: '@乙方', document_labels: ['合同'] } }, reviewDocuments(['a'], {}))
    expect(Object.keys(fields)).toEqual(['checks', 'instructions', 'document_labels'])
    const snippets = reviewCallSnippets(fields, 2)
    expect(snippets.curl).toContain('/api/v1/review-jobs')
    expect(snippets.curl).toContain('-F "files=@./document2.pdf"')
    expect(snippets.curl).toContain(`--form-string 'checks=[{"name":"甲'\\''","requirement":null,"severity":"medium"}]'`)
    expect(snippets.python).toContain('["document1.pdf","document2.pdf"]')
  })
})

describe('一起审还是分开审', () => {
  it('清单写了几种文档默认一起核对，选过就用选的', () => {
    expect(reviewMode(null, ['发票'])).toBe('together')
    expect(reviewMode(null, [])).toBe('separately')
    expect(reviewMode('separately', ['发票'])).toBe('separately')
    expect(reviewMode('together', [])).toBe('together')
  })

  it('分开审只提交没审过和失败的；都审过了整批重来', () => {
    const states = { a: 'done', b: 'failed', c: 'active' } as const
    const stateOf = (id: string) => states[id as keyof typeof states]
    expect(separateTargets(['a', 'b', 'c', 'd'], stateOf)).toEqual({ targets: ['b', 'd'], rerun: false })
    expect(separateTargets(['a'], stateOf)).toEqual({ targets: ['a'], rerun: true })
    expect(separateTargets(['c'], stateOf)).toEqual({ targets: [], rerun: false })
  })

  it('结果表里一行说清一份', () => {
    expect(resultSummary(orderChecks([check('甲', 'fail'), check('乙', 'fail'), check('丙', 'not_found')], {}))).toBe('2 条不符合，1 条没提到')
    expect(resultSummary(orderChecks([check('甲', 'pass')], {}))).toBe('都符合')
  })

  it('合并导出时第一列是文件', () => {
    const rows = reviewTableRowsByFile([
      { name: 'a.pdf', checks: [check('甲', 'pass')], decisions: {}, documentNames: {} },
      { name: 'b.pdf', checks: [check('甲', 'fail')], decisions: { '0': decided('pass') }, documentNames: {} },
    ])
    expect(rows.map((row) => row.slice(0, 2))).toEqual([['文件', '审核点'], ['a.pdf', '甲'], ['b.pdf', '甲']])
    expect(rows[2][5]).toBe('符合')
  })
})

describe('起草出来的审核点', () => {
  const drafted = (name: string) => ({ name, requirement: '要写清', severity: 'high' as const })

  it('接在后面，重名的跳过，空行去掉', () => {
    const next = appendChecks([newCheck('Ａ'), newCheck()], [drafted('a'), drafted('乙'), drafted('乙')])
    expect(next.checks.map((row) => row.name)).toEqual(['Ａ', '乙'])
    expect(next).toMatchObject({ added: 1, skipped: 2 })
  })

  it('只有自己写的内容会丢时才要确认', () => {
    const saved = [{ checks: [drafted('甲')] }]
    expect(ownChecks([newCheck()], saved)).toBe(false)
    expect(ownChecks([newCheck('甲', '要写清', 'high')], saved)).toBe(false)
    expect(ownChecks([newCheck('甲', '要写清', 'low')], saved)).toBe(true)
    expect(ownChecks([newCheck('', '只写了要求')], saved)).toBe(true)
  })
})

describe('导出批注版', () => {
  it('只认 PDF 和 docx', () => {
    expect(['.pdf', 'a.DOCX'].every(canAnnotate)).toBe(true)
    expect(['.doc', '.png', 'a.pdf.zip'].some(canAnnotate)).toBe(false)
  })

  it('文件名优先用 filename*', () => {
    expect(dispositionFileName(`attachment; filename="a.pdf"; filename*=utf-8''%E5%90%88%E5%90%8C.pdf`)).toBe('合同.pdf')
    expect(dispositionFileName('attachment; filename="a b.pdf"')).toBe('a b.pdf')
    expect(dispositionFileName(undefined)).toBeNull()
  })
})

describe('打开旧任务和换清单', () => {
  it('当时没填身份的不再按文件名补', () => {
    const labels = restoredLabels([{ document_id: 'a', label: null }, { document_id: 'b', label: '发票' }])
    expect(suggestLabels([{ documentId: 'a', name: '收货单.pdf' }], ['收货单'], labels)).toEqual({ a: '', b: '发票' })
  })

  it('自己写的或改过的换掉前要问，和现成清单一样的不用', () => {
    const list = { checks: [{ name: '甲', requirement: null, severity: 'medium' as const }], instructions: null }
    expect(unsavedDraft(emptyReviewDraft(), [list])).toBe(false)
    expect(unsavedDraft(draftFromReviewRules(list), [list])).toBe(false)
    expect(unsavedDraft({ ...draftFromReviewRules(list), instructions: '站在乙方' }, [list])).toBe(true)
    // 还有错、交不出去的也是写过的内容
    expect(unsavedDraft({ ...emptyReviewDraft(), checks: [newCheck('', '只写了要求')] }, [list])).toBe(true)
  })

  it('读不出文字的页说出来，没有这个字段当作没有', () => {
    const document = (document_id: string, unread_pages?: number[]) => ({ document_id, name: `${document_id}.pdf`, label: null, page_count: 9, unread_pages })
    expect(unreadNotice([document('a'), document('b', [])], {})).toBeNull()
    expect(unreadNotice([document('a', [2, 5]), document('b', [1])], { a: '订单' }))
      .toBe('订单 第 2、5 页，b.pdf 第 1 页没有读出文字，涉及这些页的内容请人工看。')
  })
})
