import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getApiErrorMessage, getApiErrorStatus } from '@/lib/apiError'
import { reviewService } from './review'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('./api', () => ({ default: api, api }))

const download = vi.hoisted(() => vi.fn())
vi.mock('@/lib/resultExport', async (original) => ({ ...(await original<typeof import('@/lib/resultExport')>()), downloadBlob: download }))

beforeEach(() => vi.clearAllMocks())

describe('分开审', () => {
  it('一份一个任务，一份失败不影响其余', async () => {
    api.post.mockResolvedValueOnce({ data: { id: 'j1' } }).mockRejectedValueOnce(new Error('满了')).mockResolvedValueOnce({ data: { id: 'j3' } })
    const results = await reviewService.submitEach(['a', 'b', 'c'].map((documentId) => ({ documentId, label: null })), { templateCode: 't' })
    expect(results.map((item) => [item.documentId, item.jobId ?? (item.error as Error).message])).toEqual([['a', 'j1'], ['b', '满了'], ['c', 'j3']])
    expect((api.post.mock.calls[0][1] as FormData).getAll('document_ids')).toEqual(['a'])
  })
})

describe('起草和批注版', () => {
  it('起草只传文档编号', async () => {
    api.post.mockResolvedValue({ data: { success: true, data: { checks: [], dropped: 2 } } })
    await expect(reviewService.draftChecks('a')).resolves.toEqual({ checks: [], dropped: 2 })
    expect(api.post.mock.calls[0].slice(0, 2)).toEqual(['/review-drafts', { document_id: 'a' }])
  })

  it('用服务端给的中文文件名保存', async () => {
    const data = new Blob(['x'])
    api.get.mockResolvedValue({ data, headers: { 'content-disposition': "attachment; filename*=UTF-8''%E5%90%88%E5%90%8C.pdf" } })
    await reviewService.downloadAnnotated('j', 'd', '备用.pdf')
    expect(api.get.mock.calls[0][0]).toBe('/jobs/j/review-annotated/d')
    expect(download).toHaveBeenCalledWith('合同.pdf', data)
  })

  it('二进制的报错正文也读得出原因', async () => {
    const data = new Blob([JSON.stringify({ detail: '只有 PDF 和 Word（.docx）能导出批注版' })])
    api.get.mockRejectedValue({ response: { status: 409, data } })
    const error = await reviewService.downloadAnnotated('j', 'd', 'a').catch((cause: unknown) => cause)
    expect(getApiErrorStatus(error)).toBe(409)
    expect(getApiErrorMessage(error, '失败')).toBe('只有 PDF 和 Word（.docx）能导出批注版')
    expect(download).not.toHaveBeenCalled()
  })
})
