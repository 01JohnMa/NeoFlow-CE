export interface DiffLine {
  left: string | null
  right: string | null
  changed: boolean
}

/** 按行对齐两段文本。行数不同时，多出的行记在对应一侧。 */
export function alignLines(left: string, right: string): DiffLine[] {
  const a = left.split('\n')
  const b = right.split('\n')
  const rows = Math.max(a.length, b.length)
  const lines: DiffLine[] = []
  for (let index = 0; index < rows; index += 1) {
    const leftLine = index < a.length ? a[index] : null
    const rightLine = index < b.length ? b[index] : null
    lines.push({ left: leftLine, right: rightLine, changed: leftLine !== rightLine })
  }
  return lines
}
