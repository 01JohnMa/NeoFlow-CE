import { describe, expect, it } from 'vitest'
import { FILE_TYPE_GROUPS, MAX_FILE_BYTES, MAX_MERGED_BYTES, formatMegabytes, fileProblem, mergeProblem, uploadGroups } from './filePolicy'

describe('file policy', () => {
  it('大小限制与入库设置一致', () => {
    expect(MAX_FILE_BYTES).toBe(20 * 1024 * 1024)
    expect(MAX_MERGED_BYTES).toBe(50 * 1024 * 1024)
    expect(formatMegabytes(MAX_FILE_BYTES)).toBe('20 MB')
  })

  it('图例只包含 MinerU 入库接受的类型', () => {
    const text = FILE_TYPE_GROUPS.map((group) => group.detail).join(' ')
    expect(text).toContain('PDF')
    expect(text).toContain('DOCX')
    expect(text).not.toContain('PPTX')
    expect(text).not.toContain('XLSX')
  })
})

describe('选文件时的检查', () => {
  it('格式、空文件、超限在上传前拦下', () => {
    expect(fileProblem({ name: 'a.PDF', size: 1 })).toBeNull()
    expect(fileProblem({ name: 'a.zip', size: 1 })).toBe('不支持的文件格式')
    expect(fileProblem({ name: 'a.pdf', size: 0 })).toBe('文件是空的')
    expect(fileProblem({ name: 'a.pdf', size: MAX_FILE_BYTES + 1 })).toBe('超过 20 MB')
  })

  it('只有 PDF 和图片能合并，且合并总量有上限', () => {
    expect(mergeProblem([{ name: 'a.pdf', size: 1 }, { name: 'b.jpg', size: 1 }])).toBeNull()
    expect(mergeProblem([{ name: 'a.pdf', size: 1 }, { name: 'b.docx', size: 1 }])).toContain('b.docx')
    expect(mergeProblem(Array.from({ length: 3 }, () => ({ name: 'a.pdf', size: MAX_FILE_BYTES })))).toContain('50 MB')
  })
})

describe('上传分组', () => {
  const pdf = { name: 'a.pdf', size: 1 }
  const image = { name: 'b.jpg', size: 1 }
  const word = { name: 'c.docx', size: 1 }

  it('默认一个文件一份文档', () => {
    expect(uploadGroups([pdf, word], false)).toEqual({ groups: [[pdf], [word]], rejected: [] })
  })

  it('勾了合并才合成一份', () => {
    expect(uploadGroups([pdf, image], true)).toEqual({ groups: [[pdf, image]], rejected: [] })
    // 只选了一个就谈不上合并，Word 也照常上传。
    expect(uploadGroups([word], true)).toEqual({ groups: [[word]], rejected: [] })
  })

  it('有问题的文件单独拒掉，其余照常', () => {
    const zip = { name: 'd.zip', size: 1 }
    expect(uploadGroups([pdf, zip, image], false)).toEqual({ groups: [[pdf], [image]], rejected: ['d.zip：不支持的文件格式'] })
    expect(uploadGroups([pdf, zip, image], true).groups).toEqual([[pdf, image]])
  })

  it('合并里有 Word 时一个都不传，并说明原因', () => {
    const { groups, rejected } = uploadGroups([pdf, word], true)
    expect(groups).toEqual([])
    expect(rejected).toEqual(['只有 PDF 和图片能合并，请移除 c.docx 或改为分开上传'])
  })
})
