import { describe, expect, it } from 'vitest'
import { capabilityLabel, documentDisplayName, formatDuration, jobCapability, jobSteps, jobTemplateName, stageLabel } from './workbench'
import type { ProcessingJob } from '@/types'

function job(overrides: Partial<ProcessingJob>): ProcessingJob {
  return {
    job_id: 'job-1',
    status: 'completed',
    stage: 'completed',
    progress: 100,
    document_ids: ['doc-1'],
    error: null,
    tenant_id: 'tenant-1',
    configuration_revision_id: null,
    created_at: '2026-11-08T00:00:00Z',
    updated_at: '2026-11-08T00:10:00Z',
    ...overrides,
  }
}

describe('workbench job helpers', () => {
  it('从执行快照读取能力，缺省按解析', () => {
    expect(jobCapability(job({ execution_spec: { capability: 'extract' } }))).toBe('extract')
    expect(jobCapability(job({}))).toBe('parse')
    expect(capabilityLabel('extract')).toBe('抽取')
  })
})

describe('任务进度与名称', () => {
  it('抽取任务比解析任务多一步模型抽取，完成后全部打勾', () => {
    const running = job({ status: 'processing', stage: 'llm' })
    expect(jobSteps(running, 'extract').map((step) => step.state)).toEqual(['done', 'done', 'current', 'pending'])
    expect(jobSteps(running, 'parse').map((step) => step.key)).toEqual(['queued', 'parsing', 'completed'])
    expect(jobSteps(job({}), 'extract').every((step) => step.state === 'done')).toBe(true)
  })

  it('失败的任务不标当前步骤；未知阶段的处理中任务按解析中算', () => {
    expect(jobSteps(job({ status: 'failed', stage: 'failed' }), 'parse').some((step) => step.state === 'current')).toBe(false)
    expect(jobSteps(job({ status: 'processing', stage: 'processing' }), 'parse').map((step) => step.state)).toEqual(['done', 'current', 'pending'])
  })

  it('模板名先找配置名称，找不到退到修订前缀，解析任务没有模板', () => {
    const extract = job({ configuration_id: 'cfg-1', configuration_revision_id: 'abcdef1234', execution_spec: { capability: 'extract' } })
    expect(jobTemplateName(extract, [{ id: 'cfg-1', name: '发票识别' }])).toBe('发票识别')
    expect(jobTemplateName(extract, [])).toBe('修订 abcdef12')
    expect(jobTemplateName(job({}), [{ id: 'cfg-1', name: '发票识别' }])).toBeNull()
    expect(jobTemplateName(job({ execution_spec: { capability: 'extract' } }), [])).toBe('自定义字段')
  })

  it('文档名优先用显示名', () => {
    expect(documentDisplayName({ display_name: '改名后', original_file_name: 'a.pdf', file_name: 'x.pdf' })).toBe('改名后')
    expect(documentDisplayName({ display_name: null, original_file_name: null, file_name: 'x.pdf' })).toBe('x.pdf')
  })

  it('耗时按量级换算，不出现几千秒', () => {
    expect(formatDuration(null)).toBe('—')
    expect(formatDuration(400)).toBe('不到 1 秒')
    expect(formatDuration(1400)).toBe('1 秒')
    expect(formatDuration(125000)).toBe('2 分 5 秒')
    expect(formatDuration(3600000)).toBe('1 小时')
    expect(formatDuration(4000000)).toBe('1 小时 6 分')
  })

  it('分类和拆分有自己的阶段名和模板名', () => {
    const sorting = job({ status: 'processing', stage: 'llm' })
    expect(jobSteps(sorting, 'classify').map((step) => step.label)).toEqual(['排队', '解析中', '分类中', '完成'])
    // 文档已有解析时直接到模型这一步
    expect(jobSteps(sorting, 'split').map((step) => [step.label, step.state])).toEqual([['排队', 'done'], ['解析中', 'done'], ['拆分中', 'current'], ['完成', 'pending']])
    expect(stageLabel('llm', 'extract')).toBe('模型抽取')
    expect(jobTemplateName(job({ execution_spec: { capability: 'classify', template: { name: '合同分类' } } }), [])).toBe('合同分类')
    expect(jobTemplateName(job({ execution_spec: { capability: 'split', template: null } }), [])).toBe('自定义类别')
  })
})
