import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { UploadPanel } from './UploadPanel'

vi.mock('@/services/documents', () => ({ documentsService: {} }))
vi.mock('@/hooks/useDocuments', () => ({ documentKeys: { lists: () => ['documents'] } }))

describe('上传抽屉', () => {
  it('只有选文件和上传，没有模板', () => {
    const html = renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}><UploadPanel onUploaded={() => {}} /></QueryClientProvider>)
    expect(html).toContain('选择文件，或拖到这里')
    expect(html).toContain('>上传</button>')
    expect(html).not.toContain('模板')
  })
})
