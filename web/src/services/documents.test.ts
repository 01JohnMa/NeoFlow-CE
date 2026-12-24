import { describe, expect, it, vi } from 'vitest'
import api from './api'
import { documentsService } from './documents'

vi.mock('./api', () => ({ default: { post: vi.fn() } }))

describe('document upload', () => {
  it('allows a slow upload and reports its transfer progress', async () => {
    vi.mocked(api.post).mockResolvedValueOnce({ data: { document_id: 'doc-1' } })
    const onProgress = vi.fn()
    const file = new File(['test'], 'test.pdf', { type: 'application/pdf' })

    const result = await documentsService.upload(file, { onProgress })
    const [url, , config] = vi.mocked(api.post).mock.calls.at(-1) ?? []
    expect(url).toBe('/documents/upload')
    expect(config?.timeout).toBe(300_000)
    config?.onUploadProgress?.({ loaded: 75, total: 100, bytes: 75, lengthComputable: true })
    expect(onProgress).toHaveBeenCalledWith(75)
    expect(result.document_id).toBe('doc-1')
  })
})
