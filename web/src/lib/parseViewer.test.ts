import { describe, expect, it } from 'vitest'
import {
  bboxToOverlayRect,
  getBlockTypeLabel,
} from '@/lib/parseViewer'

describe('bboxToOverlayRect', () => {
  it('把像素坐标换算为页面百分比', () => {
    expect(
      bboxToOverlayRect([100, 200, 300, 500], { width: 1000, height: 1000 }),
    ).toEqual({ left: 10, top: 20, width: 20, height: 30 })
  })

  it('支持 0-1000 归一化页面', () => {
    expect(
      bboxToOverlayRect([100, 50, 600, 500], { width: 1000, height: 1000 }),
    ).toEqual({ left: 10, top: 5, width: 50, height: 45 })
  })

  it('乱序坐标自动排序并裁剪到页面内', () => {
    expect(
      bboxToOverlayRect([1200, 500, -50, 200], { width: 1000, height: 1000 }),
    ).toEqual({ left: 0, top: 20, width: 100, height: 30 })
  })

  it('非法坐标返回 null', () => {
    expect(bboxToOverlayRect([1, 2, 3], { width: 100, height: 100 })).toBeNull()
    expect(
      bboxToOverlayRect([1, 2, 3, Number.NaN], { width: 100, height: 100 }),
    ).toBeNull()
    expect(bboxToOverlayRect([10, 10, 10, 50], { width: 100, height: 100 })).toBeNull()
    expect(bboxToOverlayRect([1, 2, 3, 4], { width: 0, height: 100 })).toBeNull()
    expect(bboxToOverlayRect(null, { width: 100, height: 100 })).toBeNull()
  })
})

describe('labels', () => {
  it('映射块类型，未知值原样返回', () => {
    expect(getBlockTypeLabel('paragraph_title')).toBe('段落标题')
    expect(getBlockTypeLabel('chart')).toBe('图表')
    expect(getBlockTypeLabel('page_number')).toBe('页码')
    expect(getBlockTypeLabel('unknown')).toBe('unknown')
    expect(getBlockTypeLabel('constructor')).toBe('constructor')
  })
})
