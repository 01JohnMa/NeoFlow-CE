import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { StaticRouter } from 'react-router-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type { ClassifyResult, SplitResult } from '@/lib/sorting'
import { ClassifyResultView } from './ClassifyResultView'
import { SplitResultView } from './SplitResultView'

vi.mock('@/services/api', () => ({ default: {}, api: {} }))

const classified: ClassifyResult = { category: '采购合同', confidence: 'high', reason: '首页写明是采购合同', source_pages: [1, 3], pages_read: 5, page_count: 5 }
const text = (html: string) => html.replace(/<!-- -->/g, '').replace(/<[^>]*>/g, '')

const split = (result: SplitResult, client = new QueryClient(), savable = true) => renderToStaticMarkup(
  <QueryClientProvider client={client}>
    <StaticRouter location="/split"><SplitResultView jobId="j" documentId="d" result={result} savable={savable} currentPage={2} /></StaticRouter>
  </QueryClientProvider>,
)

const result: SplitResult = {
  page_count: 6,
  segments: [
    { category: '采购合同', start_page: 1, end_page: 3, confidence: 'medium' },
    { category: null, start_page: 4, end_page: 4, confidence: 'low' },
  ],
  omitted_pages: [5, 6],
}

describe('分类结果', () => {
  it('给出类别、把握、理由和依据页', () => {
    const html = renderToStaticMarkup(<ClassifyResultView result={classified} onShowPage={() => {}} />)
    expect(text(html)).toContain('采购合同把握：高首页写明是采购合同')
    expect(html).toContain('查看分类依据在第 3 页的来源')
    expect(text(html)).not.toContain('读了前')
  })

  it('没对上类别、没读完时写明', () => {
    const html = text(renderToStaticMarkup(<ClassifyResultView result={{ ...classified, category: null, pages_read: 2 }} />))
    expect(html).toContain('没有对得上的类别')
    expect(html).toContain('读了前 2 页，共 5 页')
  })
})

describe('拆分结果', () => {
  it('列出各段、标出当前段，并说明没列出的页', () => {
    const html = split(result)
    expect(text(html)).toContain('采购合同第 1–3 页，把握中')
    expect(text(html)).toContain('未归类第 4 页，把握低')
    expect(text(html)).toContain('没有列出的页：第 5、6 页')
    expect(html.match(/aria-current="true"/g)).toHaveLength(1)
    expect(text(html)).toContain('存成 2 份文档')
  })

  it('原件不是 PDF 时说明不能存，也没有勾选框', () => {
    const html = split(result, new QueryClient(), false)
    expect(text(html)).toContain('不能按页存成单独的文档')
    expect(html).not.toContain('type="checkbox"')
  })

  it('存过以后给出新文档和下一步，不再重复存', () => {
    const client = new QueryClient()
    client.setQueryData(['split-documents', 'j'], [{ document_id: 'a', display_name: '甲.pdf', segment: 0 }, { document_id: 'b', display_name: '乙.pdf', segment: 1 }])
    const html = split(result, client)
    expect(html).toContain('href="/extract?doc=a&amp;doc=b"')
    expect(html).toContain('href="/documents/a"')
    expect(text(html)).toContain('已存成 2 份文档')
    expect(html).not.toContain('type="checkbox"')
  })
})
