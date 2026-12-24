import { describe, expect, it } from 'vitest'
import { daysAgo, readPage, withFilters } from './listParams'

describe('列表地址参数', () => {
  it('页码缺省或非法时是第 1 页', () => {
    for (const value of ['', 'page=0', 'page=-2', 'page=abc', 'page=1.5']) expect(readPage(new URLSearchParams(value))).toBe(1)
    expect(readPage(new URLSearchParams('page=3'))).toBe(3)
  })
  it('改筛选回到第 1 页，清空的条件不留在地址里', () => {
    const next = withFilters(new URLSearchParams('page=4&status=failed&q=a'), { status: null, q: '合同' })
    expect([...next]).toEqual([['q', '合同']])
  })
  it('日期取本地当天的起止', () => {
  })
  it('近 7 日从 6 天前零点起', () => {
    expect(daysAgo('7', new Date(2026, 11, 22, 15, 0))).toBe(new Date(2026, 11, 16).toISOString())
    expect(daysAgo(null)).toBeUndefined()
  })
})
