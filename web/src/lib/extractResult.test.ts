import { describe, expect, it } from 'vitest'
import { buildResult, labelForPath, sourcePages } from './extractResult'
import type { ExtractResultView } from '@/types/extractSchema'

const view: ExtractResultView = {
  status: 'available', origin: 'revision', target: 'per_doc', schema_hash: 'h',
  ui: {
    '/properties/title': { label: '研究名称', order: 1 },
    '/properties/criteria': { label: '入选标准', order: 2 },
    '/properties/drugs/items/properties/name': { label: '药物名称' },
  },
  schema: {
    type: 'object',
    properties: {
      title: { type: 'string' }, criteria: { type: 'array', items: { type: 'string' } },
      drugs: { type: 'array', items: { type: 'object', properties: { name: { type: 'string' } } } },
      phase: { type: 'string' }, blind: { type: 'boolean' },
    },
  },
}

describe('抽取结果映射', () => {
  const engine = {
    evidence_by_path: {
      '/title': { state: 'supported', supports: [{ page_no: 3, block_id: 'b' }, { page_no: 1, block_id: 'a' }, { page_no: 3, block_id: 'c' }] },
      '/criteria/1': { state: 'supported', supports: [{ page_no: 4, block_id: 'd' }] },
      '/drugs/0/name': { page: 2 },
      '/phase': { state: 'no_support' },
    },
  }
  const data = { title: '示例研究', criteria: ['甲', '乙'], drugs: [{ name: 'A药' }], blind: false }
  const [section] = buildResult(data, view, engine)
  const byLabel = (label: string) => section.fields.find((field) => field.label === label)!

  it('按模板顺序给出标签，没有标签时用键名', () => {
    expect(section.fields.map((field) => field.label)).toEqual(['研究名称', '入选标准', 'blind', 'drugs', 'phase'])
  })
  it('来源页去重排序，按指向结果的路径对应到每一项', () => {
    expect(byLabel('研究名称').pages).toEqual([1, 3])
    const list = byLabel('入选标准').content
    expect(list.kind === 'list' && list.items.map((item) => [item.path, item.pages])).toEqual([['/criteria/0', []], ['/criteria/1', [4]]])
    const table = byLabel('drugs').content
    expect(table.kind === 'table' && table.rows[0][0]).toMatchObject({ path: '/drugs/0/name', label: '药物名称', pages: [2] })
  })
  it('没有返回的值标记为未找到，false 是“否”', () => {
    expect(byLabel('phase').content).toEqual({ kind: 'value', text: null })
    expect(byLabel('blind').content).toEqual({ kind: 'value', text: '否' })
  })
  it('没有展示结构时按数据本身的键展示，多出来的键也保留', () => {
    const [plain] = buildResult({ a: 0, b: { c: '' } })
    expect(plain.fields.map((field) => field.label)).toEqual(['a', 'b'])
    expect(plain.fields[0].content).toEqual({ kind: 'value', text: '0' })
    expect(plain.fields[1].content).toMatchObject({ kind: 'group', fields: [{ label: 'c', content: { text: null } }] })
  })
  it('逐页结果分组，路径带组序号', () => {
    const sections = buildResult([{ title: 'x' }, { title: 'y' }], { ...view, target: 'per_page' })
    expect(sections.map((item) => [item.title, item.fields[0].path])).toEqual([['第 1 组', '/0/title'], ['第 2 组', '/1/title']])
  })
  it('按路径找字段名', () => {
    expect(labelForPath([section], '/drugs')).toBe('drugs')
    expect(labelForPath([section], '/nope')).toBeNull()
  })
  it('引擎信息缺失时没有来源', () => {
    expect(sourcePages({ name: 'mineru' }).size).toBe(0)
    expect(sourcePages(null).size).toBe(0)
  })
})
