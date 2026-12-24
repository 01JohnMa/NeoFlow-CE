import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { ExtractResultView } from './ExtractResultView'

describe('抽取结果表', () => {
  const data = { sponsor: '示例制药', phase: null, sites: ['北京', '上海'] }
  const engine = { evidence_by_path: { '/sponsor': { supports: [{ page_no: 2 }] }, '/sites/1': { supports: [{ page_no: 5 }] } } }

  it('值和来源页在同一张表里，缺失写未找到，不露出路径', () => {
    const html = renderToStaticMarkup(<ExtractResultView fileName="a.pdf" data={data} engine={engine} onLocate={() => {}} />)
    expect(html).toContain('示例制药')
    expect(html).toContain('第 2 页')
    expect(html).toContain('第 5 页')
    expect(html).toContain('3 个字段，找到')
    expect(html).toMatch(/原文里没找到的 1 个.*phase/)
    expect(html.replace(/<[^>]*>/g, '')).not.toContain('/sites')
    expect(html).not.toContain('&quot;')
  })
  it('不能定位时来源只读', () => {
    const html = renderToStaticMarkup(<ExtractResultView fileName="a.pdf" data={data} engine={engine} />)
    expect(html).toContain('第 2 页')
    expect(html).not.toContain('查看sponsor')
  })
})
