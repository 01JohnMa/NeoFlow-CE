import { describe, expect, it } from 'vitest'
import { buildResult } from './extractResult'
import { fieldPages, fieldText, toCsv, toTsv } from './resultExport'

const engine = { evidence_by_path: { '/arms/0/name': { supports: [{ page_no: 4 }] }, '/arms/1/name': { supports: [{ page_no: 2 }] } } }
const fields = buildResult({ title: '方案', criteria: ['甲', '乙'], arms: [{ name: 'A', dose: 3 }, { name: 'B', dose: null }], none: null }, null, engine)[0].fields
const text = (key: string) => fieldText(fields.find((field) => field.label === key)!)

describe('resultExport', () => {
  it('把嵌套结果压成一格', () => {
    expect(text('title')).toBe('方案')
    expect(text('criteria')).toBe('甲\n乙')
    expect(text('arms')).toBe('name：A；dose：3\nname：B')
    expect(text('none')).toBe('')
  })

  it('汇总下级来源页', () => {
    expect(fieldPages(fields.find((field) => field.label === 'arms')!)).toEqual([2, 4])
  })

  it('转义分隔符，拦住公式，保留负数', () => {
    expect(toCsv([['a,b', '说"好"', '=1+1', '-3.5', '-x']])).toBe('\ufeff"a,b","说""好""",\'=1+1,-3.5,\'-x')
    expect(toTsv([['一\n二', 'a,b']])).toBe('"一\n二"\ta,b')
  })
})
