import { beforeEach, describe, expect, it, vi } from 'vitest'
import { compareService } from './compare'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('./api', () => ({ default: api, api }))

beforeEach(() => vi.clearAllMocks())

describe('比对服务', () => {
  it('按原来的、新的顺序提交', async () => {
    api.post.mockResolvedValue({ data: { id: 'j1' } })
    await expect(compareService.submit('old', 'new')).resolves.toBe('j1')
    expect(api.post.mock.calls[0][0]).toBe('/v1/compare-jobs')
    expect((api.post.mock.calls[0][1] as FormData).getAll('document_ids')).toEqual(['old', 'new'])
  })

  it('从控制台接口读结果，404 当作还没有', async () => {
    api.get.mockResolvedValueOnce({ data: { success: true, data: { job_id: 'j1', result: { changes: [] } } } }).mockRejectedValueOnce({ response: { status: 404 } }).mockRejectedValueOnce({ response: { status: 500 } })
    await expect(compareService.getResult('j1')).resolves.toEqual({ changes: [] })
    await expect(compareService.getResult('j1')).resolves.toBeNull()
    await expect(compareService.getResult('j1')).rejects.toBeTruthy()
    expect(api.get.mock.calls[0][0]).toBe('/jobs/j1/compare-result')
  })
})
