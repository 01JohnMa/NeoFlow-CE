/** 与文档入库规则一致：单文件 20MB，合并后 50MB。 */
export const MAX_FILE_BYTES = 20 * 1024 * 1024
export const MAX_MERGED_BYTES = 50 * 1024 * 1024

export const FILE_TYPE_GROUPS = [
  { label: '文档', detail: 'PDF、DOC、DOCX' },
  { label: '图片', detail: 'PNG、JPG、TIFF、BMP' },
] as const

export const ACCEPT_EXTENSIONS = '.pdf,.png,.jpg,.jpeg,.tiff,.tif,.bmp,.doc,.docx,.xlsx,.xls,.csv,.tsv,.pptx,.ppt,.rtf,.webp,.txt'

export function formatMegabytes(bytes: number): string {
  return `${Math.round(bytes / (1024 * 1024))} MB`
}

/** 只有 PDF 和图片能拼成一份文档，Office 和文本类走原生解析（ADR-0012）。 */
const MERGEABLE_EXTENSIONS = ['.pdf', '.png', '.jpg', '.jpeg', '.tiff', '.tif', '.bmp', '.webp']

function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.')
  return dot < 0 ? '' : name.slice(dot).toLowerCase()
}

/** 上传前就能看出来的问题；能传返回 null。 */
export function fileProblem(file: { name: string; size: number }): string | null {
  if (!ACCEPT_EXTENSIONS.split(',').includes(extensionOf(file.name))) return '不支持的文件格式'
  if (file.size === 0) return '文件是空的'
  if (file.size > MAX_FILE_BYTES) return `超过 ${formatMegabytes(MAX_FILE_BYTES)}`
  return null
}

export function mergeProblem(files: { name: string; size: number }[]): string | null {
  const unmergeable = files.find((file) => !MERGEABLE_EXTENSIONS.includes(extensionOf(file.name)))
  if (unmergeable) return `只有 PDF 和图片能合并，请移除 ${unmergeable.name} 或改为分开上传`
  if (files.reduce((sum, file) => sum + file.size, 0) > MAX_MERGED_BYTES) {
    return `合并后超过 ${formatMegabytes(MAX_MERGED_BYTES)}，请减少文件或改为分开上传`
  }
  return null
}

/** 选中的文件分成几次上传：默认一个文件一份文档，merge 时合成一份。
 * 单个文件有问题只拒掉它；要合并却合不了时一个都不传，免得合出一份缺页的文档。 */
export function uploadGroups<T extends { name: string; size: number }>(files: T[], merge: boolean): { groups: T[][]; rejected: string[] } {
  const rejected: string[] = []
  const usable = files.filter((file) => {
    const reason = fileProblem(file)
    if (reason) rejected.push(`${file.name}：${reason}`)
    return !reason
  })
  if (!merge || usable.length < 2) return { groups: usable.map((file) => [file]), rejected }
  const problem = mergeProblem(usable)
  return problem ? { groups: [], rejected: [...rejected, problem] } : { groups: [usable], rejected }
}

export function uploadHint(merge: boolean): string {
  return merge
    ? `只能合成 PDF 和图片，合计不超过 ${formatMegabytes(MAX_MERGED_BYTES)}`
    : `可以一次选多个，每个不超过 ${formatMegabytes(MAX_FILE_BYTES)}`
}
