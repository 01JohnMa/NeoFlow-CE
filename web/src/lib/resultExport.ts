import type { ResultField } from './extractResult'

/** 一个字段压成一格文字：列表一项一行，表格一行一条并带列名。 */
export function fieldText(field: ResultField): string {
  const { content } = field
  switch (content.kind) {
    case 'value': return content.text ?? ''
    case 'list': return content.items.map(fieldText).filter(Boolean).join('\n')
    case 'group': return labelled(content.fields, '\n')
    case 'table': return content.rows.map((row) => labelled(row, '；')).filter(Boolean).join('\n')
  }
}

function labelled(fields: ResultField[], separator: string): string {
  return fields.flatMap((field) => {
    const text = fieldText(field)
    return text ? [`${field.label}：${text}`] : []
  }).join(separator)
}

/** 字段及其下级引用到的全部页码。 */
export function fieldPages(field: ResultField): number[] {
  const { content } = field
  const nested = content.kind === 'group' ? content.fields
    : content.kind === 'list' ? content.items
      : content.kind === 'table' ? content.rows.flat() : []
  return [...new Set([...field.pages, ...nested.flatMap(fieldPages)])].sort((a, b) => a - b)
}

/** 表格软件会把这些开头当公式执行；负数是正常数据，不加引号。 */
function safeCell(value: string): string {
  return /^[=+@\t\r]/.test(value) || (value.startsWith('-') && !/^-\d+(\.\d+)?$/.test(value)) ? `'${value}` : value
}

function delimited(rows: string[][], separator: string): string {
  return rows.map((row) => row.map((cell) => {
    const value = safeCell(cell)
    return /["\n\r]/.test(value) || value.includes(separator) ? `"${value.replace(/"/g, '""')}"` : value
  }).join(separator)).join('\r\n')
}

/** 带 BOM，Excel 双击打开时中文不乱码。 */
export const toCsv = (rows: string[][]): string => `\ufeff${delimited(rows, ',')}`

/** 粘贴到 Excel、飞书表格时按单元格展开。 */
export const toTsv = (rows: string[][]): string => delimited(rows, '\t')

export function downloadText(fileName: string, text: string, type: string): void {
  downloadBlob(fileName, new Blob([text], { type: `${type};charset=utf-8` }))
}

export function downloadBlob(fileName: string, blob: Blob): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = fileName.replace(/[\\/:*?"<>|]/g, '_')
  link.click()
  URL.revokeObjectURL(url)
}

/** 从 Content-Disposition 取文件名；filename* 是中文名，优先用它。 */
export function dispositionFileName(header: string | undefined): string | null {
  const encoded = header?.match(/filename\*=(?:UTF-8'')?([^;]+)/i)?.[1]
  if (encoded) {
    try {
      return decodeURIComponent(encoded.trim())
    } catch {
      return null
    }
  }
  return header?.match(/filename="?([^";]+)"?/i)?.[1] ?? null
}
