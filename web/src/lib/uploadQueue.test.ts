import { describe, expect, it, vi } from 'vitest'
import { runUpload, type UploadItem } from './uploadQueue'

const file = (name: string) => ({ name, size: 1 }) as File

function setup(names: string[], upload = vi.fn<(files: File[]) => Promise<void>>(async () => {})) {
  let items: UploadItem[] = names.map((name, id) => ({ id, file: file(name), status: 'waiting' }))
  const run = (merge = false) => runUpload(items, merge, {
    upload,
    describe: (error) => (error as Error).message,
    update: (ids, patch) => { items = items.map((item) => (ids.includes(item.id) ? { ...item, ...patch } : item)) },
  })
  return { run, upload, get: () => items }
}

describe('上传队列', () => {
  it('默认一个文件一次上传', async () => {
    const t = setup(['a', 'b'])
    expect(await t.run()).toBe(true)
    expect(t.upload.mock.calls.map(([files]) => files.length)).toEqual([1, 1])
    expect(t.get().map((item) => item.status)).toEqual(['done', 'done'])
  })

  it('合并时只上传一次', async () => {
    const t = setup(['a', 'b'])
    await t.run(true)
    expect(t.upload.mock.calls.map(([files]) => files.length)).toEqual([2])
  })

  it('重试只处理失败的，已上传的不重复上传', async () => {
    const upload = vi.fn<(files: File[]) => Promise<void>>(async () => {}).mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error('忙'))
    const t = setup(['a', 'b'], upload)
    expect(await t.run()).toBe(false)
    expect(t.get()[1]).toMatchObject({ status: 'failed', error: '忙' })

    expect(await t.run()).toBe(true)
    expect(upload.mock.calls.map(([files]) => files[0].name)).toEqual(['a', 'b', 'b'])
  })
})
