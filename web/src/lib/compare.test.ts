import { describe, expect, it } from 'vitest'
import {
  compareRows, compareTableRows, filterOptions, filterRows, headline, marksOn, nextIndex, pageLabel, placeInSlots, startBlocker, updateSlot,
  type Change, type ChangeSide, type CompareResult, type Slot, type Slots,
} from './compare'

const side = (text: string, ...pages: number[]): ChangeSide => ({ text, context_before: '前', context_after: '后', places: pages.map((page) => ({ page, box: [0.1, 0.2, 0.9, 0.3] })) })
const change = (patch: Partial<Change>): Change => ({ type: 'changed', before: side('十天', 2), after: side('三十天', 3), has_number: true, scanned: false, ...patch })
const result: CompareResult = {
  documents: [],
  summary: { changed: 1, added: 1, removed: 0, moved: 0, punctuation: 1 },
  changes: [change({}), change({ type: 'added', before: side('', 4), after: side('新条款', 4), has_number: false, scanned: true })],
  punctuation: [{ before: '，', after: '。', context_before: '付款', context_after: '交货', before_page: 1, after_page: 2 }],
}
const slot = (id: string, patch: Partial<Slot> = {}): Slot => ({ key: id, name: id, documentId: id, status: 'ready', ...patch })

describe('两个位置', () => {
  it('两份一起来按顺序占满，一份放进点的位置', () => {
    const [a, b, c] = [slot('a'), slot('b'), slot('c')]
    expect(placeInSlots([c, null], [a, b], 1)).toEqual([a, b])
    expect(placeInSlots([a, null], [b], 1)).toEqual([a, b])
    expect(placeInSlots([a, b], [c], 0)).toEqual([c, b])
  })

  it('交换过位置之后上传结果仍写到原来那一项', () => {
    const slots: Slots = [slot('b'), slot('a', { status: 'uploading' })]
    expect(updateSlot(slots, 'a', { status: 'ready' })[1]?.status).toBe('ready')
  })

  it('说清还差什么', () => {
    expect(startBlocker([null, null])).toBe('先选两份文档')
    expect(startBlocker([slot('a'), null])).toBe('还差新的那份')
    expect(startBlocker([slot('a'), slot('b', { status: 'uploading', documentId: undefined })])).toBe('等文件传完')
    expect(startBlocker([slot('a'), slot('a')])).toBe('两边是同一份文档')
    expect(startBlocker([slot('a'), slot('b')])).toBe('')
  })
})

describe('结果', () => {
  it('标题先说结论', () => {
    const documents = [{ document_id: 'a', name: '合同.pdf', page_count: 3, unread_pages: [] }]
    expect(headline({ summary: { changed: 8, added: 3, removed: 1, moved: 0, punctuation: 2 }, documents })).toBe('12 处改动：8 处修改，3 处新增，1 处删除')
    expect(headline({ summary: { changed: 0, added: 0, removed: 0, moved: 0, punctuation: 3 }, documents })).toBe('内容相同，只有 3 处标点不同')
    expect(headline({ summary: { changed: 0, added: 0, removed: 0, moved: 0, punctuation: 0 }, documents })).toBe('两份内容相同')
    expect(headline({ summary: { changed: 0, added: 0, removed: 0, moved: 0, punctuation: 0 }, documents: [{ ...documents[0], unread_pages: [2] }] })).toBe('读出来的内容相同')
  })

  it('只给出有的几类，标点单独看', () => {
    expect(filterOptions(result).map((item) => item.label)).toEqual(['全部', '涉及数字', '修改', '新增', '标点'])
    const rows = compareRows(result)
    expect(filterRows(rows, 'all')).toHaveLength(2)
    expect(filterRows(rows, 'number').map((row) => row.key)).toEqual(['c0'])
    expect(filterRows(rows, 'punctuation')[0].after.text).toBe('。')
  })

  it('页号相同只写一个，跨页写范围', () => {
    expect(pageLabel(change({}))).toBe('第 2 页 → 第 3 页')
    expect(pageLabel(change({ before: side('a', 4), after: side('b', 4) }))).toBe('第 4 页')
    expect(pageLabel(change({ before: side('a', 2, 3), after: side('b', 3) }))).toBe('第 2–3 页 → 第 3 页')
  })

  it('只在有这处改动的页上标框', () => {
    expect(marksOn(side('a', 2), 2)).toEqual([[0.1, 0.2, 0.9, 0.3]])
    expect(marksOn(side('a', 2), 3)).toBeUndefined()
    expect(marksOn({ ...side('a'), places: [{ page: 2, box: null }] }, 2)).toEqual([])
  })

  it('方向键到头就停', () => {
    expect(nextIndex('ArrowDown', 1, 3)).toBe(2)
    expect(nextIndex('ArrowDown', 2, 3)).toBe(2)
    expect(nextIndex('ArrowUp', 0, 3)).toBe(0)
    expect(nextIndex('End', 0, 3)).toBe(2)
    expect(nextIndex('a', 0, 3)).toBeNull()
  })

  it('导出表格里标点排在最后并带前后文', () => {
    const table = compareTableRows(result)
    expect(table[1]).toEqual(['修改', '2', '十天', '3', '三十天', '是', ''])
    expect(table[2]).toEqual(['新增', '4', '', '4', '新条款', '', '是'])
    expect(table[3]).toEqual(['标点', '1', '付款，交货', '2', '付款。交货', '', ''])
  })
})
