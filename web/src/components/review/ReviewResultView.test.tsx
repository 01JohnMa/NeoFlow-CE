import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type { CheckResult, Decisions, ReviewResult } from '@/lib/review'
import { ReviewResultView } from './ReviewResultView'

vi.mock('@/services/api', () => ({ default: {}, api: {} }))

const text = (html: string) => html.replace(/<!-- -->/g, '').replace(/<[^>]*>/g, '')

const check = (patch: Partial<CheckResult> & Pick<CheckResult, 'name' | 'status'>): CheckResult => ({
  requirement: null, severity: 'medium', confidence: 'high', conclusion: '', evidence: [], issues: [], calculations: [], ...patch,
})

const result = (checks: CheckResult[]): ReviewResult => ({
  documents: [], checks, summary: { pass: 0, fail: 0, not_found: 0, not_applicable: 0, undetermined: 0 },
})

const render = (checks: CheckResult[], decisions: Decisions = {}) => renderToStaticMarkup(
  <ReviewResultView result={result(checks)} decisions={decisions} documentNames={{ a: '订单.pdf', b: '发票.pdf' }} onDecide={async () => {}} onWithdraw={async () => {}} />,
)

const failed = check({
  name: '金额一致', status: 'fail', severity: 'high', confidence: 'low', conclusion: '发票金额多 100 元', requirement: '订单和发票金额相同',
  issues: [{ description: '两处金额不同', suggestion: '改成 1500', evidence: [{ document_id: 'b', page: 3, quote: '合计 1600', box: null }] }],
  calculations: [{ about: '合计', left: '1200 + 300', op: '=', right: '1600', holds: false }],
})

describe('审核结果', () => {
  it('第一条有问题的默认打开，符合的不在“有问题”里', () => {
    const html = text(render([check({ name: '签订日期', status: 'pass' }), failed, check({ name: '交货期', status: 'not_found' })]))
    expect(html).toContain('3 条里有 1 条不符合，1 条没提到')
    expect(html).not.toContain('签订日期')
    expect(html).toContain('要求：订单和发票金额相同')
    expect(html).toContain('合计 1600发票.pdf第3页')
    expect(html).toContain('建议：改成 1500')
    expect(html).toContain('合计：1200 + 300 = 1600，不成立')
    expect(html).toContain('把握不大，建议人工看一眼')
    expect(html).toContain('同意改为符合改为不适用')
    expect(html.match(/备注（选填）/g) ?? []).toHaveLength(0)
  })

  it('没提到的只能改结论，没有“同意”', () => {
    const html = text(render([check({ name: '交货期', status: 'not_found' })]))
    expect(html).toContain('改为符合改为不符合改为不适用')
    expect(html).not.toContain('同意')
  })

  it('人工结论写明谁定的，程序结论仍然看得到', () => {
    // 改成符合后没有要处理的了，默认看全部
    const html = render([failed], { '0': { status: 'pass', note: '已补发票', decided_by_name: '王工', decided_at: '2026-12-01T00:00:00Z' } })
    expect(text(html)).toContain('1 条都符合')
    expect(text(html)).toContain('人工改过')
    expect(html).toContain('aria-expanded="false"')
  })

  it('有读不出文字的页时在清单上面提醒', () => {
    const html = text(renderToStaticMarkup(
      <ReviewResultView
        result={{ ...result([failed]), documents: [{ document_id: 'a', name: '订单.pdf', label: null, page_count: 6, unread_pages: [2, 5] }] }}
        decisions={{}} documentNames={{ a: '订单.pdf' }} onDecide={async () => {}} onWithdraw={async () => {}}
      />,
    ))
    expect(html).toContain('订单.pdf 第 2、5 页没有读出文字，涉及这些页的内容请人工看。')
    expect(html.indexOf('没有读出文字')).toBeLessThan(html.indexOf('金额一致'))
  })
})
