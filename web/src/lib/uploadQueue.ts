/** 上传抽屉里的队列：逐份上传，失败的可以原地重试。 */

export interface UploadItem {
  id: number
  file: File
  status: 'waiting' | 'uploading' | 'done' | 'failed'
  error?: string
}

export interface UploadDeps {
  /** 一次请求里的全部文件合成一份文档（ADR-0012）。 */
  upload: (files: File[]) => Promise<unknown>
  update: (ids: number[], patch: Partial<UploadItem>) => void
  describe: (error: unknown) => string
}

/** 返回是否全部成功。已传上去的不再处理。 */
export async function runUpload(items: UploadItem[], merge: boolean, deps: UploadDeps): Promise<boolean> {
  const pending = items.filter((item) => item.status !== 'done')
  const groups = merge ? [pending] : pending.map((item) => [item])
  let succeeded = true
  for (const group of groups) {
    if (!group.length) continue
    const ids = group.map((item) => item.id)
    deps.update(ids, { status: 'uploading', error: undefined })
    try {
      await deps.upload(group.map((item) => item.file))
      deps.update(ids, { status: 'done' })
    } catch (error) {
      succeeded = false
      deps.update(ids, { status: 'failed', error: deps.describe(error) })
    }
  }
  return succeeded
}
