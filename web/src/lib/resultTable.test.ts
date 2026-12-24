import { describe, expect, it } from 'vitest'
import { buildResultTable, cellText, emptyColumns, exportRows, type TemplateDefinition } from './resultTable'
import type { TemplateResultRow } from '@/services/results'

const definition: TemplateDefinition = {
  data_schema: {
    type: 'object',
    properties: { amount: { type: ['number', 'null'] }, 'a/b': { type: 'string' }, note: { type: 'string' } },
  },
  ui: { '/properties/amount': { label: '金额', order: 2 }, '/properties/note': { label: '备注', order: 3 } },
}

const source = (job: string, data: unknown, status: TemplateResultRow['status'] = 'completed'): TemplateResultRow => ({
  job_id: job, document_id: `d-${job}`, document_name: `${job}.pdf`, status, error: null,
  created_at: '2026-01-01T00:00:00Z', data,
})

describe('结果表', () => {
  it('没有结果时也按模板列出字段和顺序，数值列单独标出', () => {
    const { columns, rows } = buildResultTable(definition, [])
    expect(columns.map(({ label, numeric }) => [label, numeric])).toEqual([['金额', true], ['备注', false], ['a/b', false]])
    expect(rows).toEqual([])
  })

  it('结果里多出来的字段排在后面，单元格按字段名对齐', () => {
    const { columns, rows } = buildResultTable(definition, [source('j1', { 'a/b': 'x', extra: ['1', '2'], amount: 0 })])
    expect(columns.map((column) => column.label)).toEqual(['金额', '备注', 'a/b', 'extra'])
    expect(columns.map((column) => cellText(rows[0], column.key))).toEqual(['0', '', 'x', '1\n2'])
    expect(rows[0].cells['a~1b'].path).toBe('/a~1b')
  })

  it('逐页结果一组一行，单元格路径带序号', () => {
    const { rows } = buildResultTable(definition, [source('j1', [{ amount: 1 }, { amount: 2 }])])
    expect(rows.map((row) => [row.section, row.cells.amount.path])).toEqual([['第 1 组', '/0/amount'], ['第 2 组', '/1/amount']])
  })

  it('未完成和没有内容的结果各占一行、不产生多余的列', () => {
    const { columns, rows } = buildResultTable(definition, [
      source('j1', null, 'failed'), source('j2', null), source('j3', []),
    ])
    expect(rows).toHaveLength(3)
    expect(columns).toHaveLength(3)
  })

  it('只有已完成的行决定哪些列是空的', () => {
    const table = buildResultTable(definition, [source('j1', { amount: 1 }), source('j2', null, 'processing')])
    expect([...emptyColumns(table.columns, table.rows)]).toEqual(['note', 'a~1b'])
    const pending = buildResultTable(definition, [source('j2', null, 'processing')])
    expect(emptyColumns(pending.columns, pending.rows).size).toBe(0)
  })

  it('导出只含已完成的行和全部字段', () => {
    const rows = exportRows(definition, [source('j1', { amount: 1 }), source('j2', null, 'failed')], () => '时间')
    expect(rows).toEqual([['文件名', '抽取时间', '金额', '备注', 'a/b'], ['j1.pdf', '时间', '1', '', '']])
  })
})
