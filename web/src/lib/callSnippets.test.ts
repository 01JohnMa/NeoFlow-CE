import { describe, expect, it, vi } from 'vitest'
import { extractCallSnippets, parseCallSnippets, sortCallSnippets } from './callSnippets'
import { sortFormFields } from '@/services/sorting'

vi.mock('@/services/api', () => ({ default: {} }))

describe('call snippets', () => {
  it('解析片段带上当前模式和页范围', () => {
    const snippets = parseCallSnippets({
      parseMode: 'vlm',
      language: 'ch',
      enableFormula: true,
      enableTable: false,
      removeWatermark: false,
      watermarkKeywords: '',
      targetPages: '1-2',
    })
    expect(snippets.curl).toContain('/api/v1/parse-jobs')
    expect(snippets.curl).toContain('parse_mode=vlm')
    expect(snippets.python).toContain('target_pages')
    expect(snippets.typescript).toContain('enable_table')
  })

  it('抽取片段写入模板编码', () => {
    const snippets = extractCallSnippets({ templateCode: 'inspection' })
    expect(snippets.curl).toContain("template_code=inspection")
    expect(snippets.python).toContain('/api/v1/extract-jobs')
  })

  it('分类和拆分片段带上规则或模板编码', () => {
    const rules = { categories: [{ name: "甲方's 合同", description: null }], instructions: '@附件不切开', allow_uncategorized: 'omit' as const }
    const split = sortCallSnippets('split', sortFormFields({ rules }))
    expect(split.curl).toContain('/api/v1/split-jobs')
    expect(split.curl).toContain(`--form-string 'categories=[{"name":"甲方'\\''s 合同","description":null}]'`)
    expect(split.curl).toContain("--form-string 'instructions=@附件不切开'")
    expect(split.python).toContain('"allow_uncategorized": "omit"')
    const classify = sortCallSnippets('classify', sortFormFields({ templateCode: 'tpl_1' }))
    expect(classify.typescript).toContain('body.append("template_code", "tpl_1")')
    expect(classify.typescript).toContain('${process.env.NEOFLOW_API}/api/v1/classify-jobs`')
    expect(classify.curl).not.toContain('categories')
  })
})
