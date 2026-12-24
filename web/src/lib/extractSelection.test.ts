import { describe, expect, it } from 'vitest'
import type { ExtractConfiguration } from '@/services/extract'
import {
  configurationDefinitionPreview,
  resultMatchesJob,
  resolveSelectedConfigId,
  selectableConfigurations,
} from '@/lib/extractSelection'

function makeConfig(
  overrides: Pick<ExtractConfiguration, 'id' | 'status'> & Partial<ExtractConfiguration>,
): ExtractConfiguration {
  return {
    name: overrides.id,
    code: null,
    type: 'extract',
    current_revision_id: null,
    ...overrides,
  }
}

describe('resultMatchesJob', () => {
  it('结果 job_id 与所选 Job 一致才允许展示', () => {
    expect(resultMatchesJob({ job_id: 'job-1' }, 'job-1')).toBe(true)
  })

  it('结果 job_id 不一致、缺失结果或未选 Job 时拒绝展示', () => {
    expect(resultMatchesJob({ job_id: 'job-other' }, 'job-1')).toBe(false)
    expect(resultMatchesJob(null, 'job-1')).toBe(false)
    expect(resultMatchesJob({ job_id: 'job-1' }, null)).toBe(false)
  })
})

describe('selectableConfigurations', () => {
  it('排除已归档配置', () => {
    const configs = [
      makeConfig({ id: 'c1', status: 'draft' }),
      makeConfig({ id: 'c2', status: 'published' }),
      makeConfig({ id: 'c3', status: 'archived' }),
    ]
    expect(selectableConfigurations(configs).map((config) => config.id)).toEqual(['c1', 'c2'])
  })
})

describe('resolveSelectedConfigId', () => {
  const configs = [
    makeConfig({ id: 'c1', status: 'draft' }),
    makeConfig({ id: 'c2', status: 'published' }),
  ]

  it('无可用配置时清空选择', () => {
    expect(resolveSelectedConfigId([], 'c1')).toBe('')
  })

  it('保留仍然有效的选择，否则选择首个配置', () => {
    expect(resolveSelectedConfigId(configs, 'c2')).toBe('c2')
    expect(resolveSelectedConfigId(configs, 'archived')).toBe('c1')
  })
})

describe('configurationDefinitionPreview', () => {
  it('有 data_schema 时返回 schema 预览', () => {
    const preview = configurationDefinitionPreview({
      draft_definition: { data_schema: { type: 'object' } },
    })
    expect(preview).toEqual({ kind: 'schema', schema: { type: 'object' } })
  })

  it('缺少 schema 时不推导其他字段格式', () => {
    expect(configurationDefinitionPreview({ draft_definition: {} })).toEqual({ kind: 'empty' })
  })

  it('draft_definition 缺失时按已发布模板处理', () => {
    expect(configurationDefinitionPreview({ draft_definition: null })).toEqual({
      kind: 'published-template',
    })
    expect(configurationDefinitionPreview(null)).toEqual({ kind: 'published-template' })
  })

  it('draft_definition 为空对象时提示没有可预览的定义', () => {
    expect(configurationDefinitionPreview({ draft_definition: {} })).toEqual({ kind: 'empty' })
  })
})
