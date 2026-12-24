import { describe, expect, it } from 'vitest'
import { generateTemplateCode, pickPublishedExtractConfigurations } from './configuration'
import type { Configuration } from '@/types'

function makeConfiguration(overrides: Partial<Configuration>): Configuration {
  return {
    id: 'config-1',
    tenant_id: 'tenant-1',
    project_id: 'project-1',
    name: '配置',
    code: 'config_code',
    description: null,
    type: 'extract',
    status: 'published',
    draft_definition: { fields: [] },
    current_revision_id: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('pickPublishedExtractConfigurations', () => {
  it('保留已发布、extract 类型且有编码的配置', () => {
    const kept = makeConfiguration({})
    expect(pickPublishedExtractConfigurations([kept])).toEqual([kept])
  })

  it('过滤草稿与已归档配置', () => {
    const draft = makeConfiguration({ id: 'draft', status: 'draft' })
    const archived = makeConfiguration({ id: 'archived', status: 'archived' })
    const published = makeConfiguration({ id: 'published' })
    expect(pickPublishedExtractConfigurations([draft, archived, published])).toEqual([published])
  })

  it('过滤非 extract 类型', () => {
    const classify = makeConfiguration({ id: 'classify', type: 'classify' })
    const extract = makeConfiguration({ id: 'extract' })
    expect(pickPublishedExtractConfigurations([classify, extract])).toEqual([extract])
  })

  it('过滤缺少编码的配置', () => {
    const noCode = makeConfiguration({ id: 'no-code', code: null })
    const withCode = makeConfiguration({ id: 'with-code', code: 'has_code' })
    expect(pickPublishedExtractConfigurations([noCode, withCode])).toEqual([withCode])
  })
})

describe('generateTemplateCode', () => {
  it('每次生成不同的 tpl_ 前缀十六进制编码', () => {
    const codes = new Set(Array.from({ length: 50 }, () => generateTemplateCode()))
    expect(codes.size).toBe(50)
    for (const code of codes) expect(code).toMatch(/^tpl_[0-9a-f]{10}$/)
  })
})
