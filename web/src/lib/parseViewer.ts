// 键是 MinerU 的块类型名；没列出的类型（含今后新增的）显示原名。
const BLOCK_TYPE_LABELS = new Map<string, string>([
  ['doc_title', '文档标题'],
  ['paragraph_title', '段落标题'],
  ['text', '正文'],
  ['list', '列表'],
  ['index', '目录'],
  ['ref_text', '参考文献'],
  ['table', '表格'],
  ['image', '图片'],
  ['chart', '图表'],
  ['equation', '公式'],
  ['code', '代码'],
  ['header', '页眉'],
  ['footer', '页脚'],
  ['page_number', '页码'],
  ['aside_text', '页边文字'],
  ['page_footnote', '页面脚注'],
])

export function getBlockTypeLabel(type: string): string {
  return BLOCK_TYPE_LABELS.get(type) ?? type
}

export interface OverlayRect {
  left: number
  top: number
  width: number
  height: number
}

function clampPercent(value: number): number {
  return Math.min(100, Math.max(0, value))
}

function round2(value: number): number {
  return Math.round(value * 100) / 100
}

/**
 * 把块 bbox（页面像素或 0-1000 归一化）换算为相对页面的百分比矩形。
 * 无效坐标（缺字段/非数字/零页尺寸/零面积）返回 null。
 */
export function bboxToOverlayRect(
  bbox: readonly number[] | null | undefined,
  page: { width?: number | null; height?: number | null },
): OverlayRect | null {
  if (!bbox || bbox.length < 4) return null
  const [x0, y0, x1, y1] = bbox
  if (![x0, y0, x1, y1].every((value) => Number.isFinite(value))) return null

  const pageWidth = Number(page?.width)
  const pageHeight = Number(page?.height)
  if (!Number.isFinite(pageWidth) || !Number.isFinite(pageHeight)) return null
  if (pageWidth <= 0 || pageHeight <= 0) return null

  const left = clampPercent((Math.min(x0, x1) / pageWidth) * 100)
  const top = clampPercent((Math.min(y0, y1) / pageHeight) * 100)
  const right = clampPercent((Math.max(x0, x1) / pageWidth) * 100)
  const bottom = clampPercent((Math.max(y0, y1) / pageHeight) * 100)
  const width = right - left
  const height = bottom - top

  if (width <= 0 || height <= 0) return null
  return {
    left: round2(left),
    top: round2(top),
    width: round2(width),
    height: round2(height),
  }
}
