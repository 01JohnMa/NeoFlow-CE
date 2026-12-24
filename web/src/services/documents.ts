import api from './api'
import type {
  Document,
  UploadResponse,
  DocumentListResponse,
} from '@/types'

export const documentsService = {
  // Upload one document from one submission: multiple files are assembled
  // into a single Document server-side (ADR-0012)
  async upload(
    file: File | File[],
    options?: {
      onProgress?: (progress: number) => void
    }
  ): Promise<UploadResponse> {
    const formData = new FormData()
    const files = Array.isArray(file) ? file : [file]
    files.forEach((f) => formData.append('files', f))

    const response = await api.post<UploadResponse>('/documents/upload', formData, {
      timeout: 300_000,
      headers: {
        'Content-Type': 'multipart/form-data',
      },
      onUploadProgress: (progressEvent) => {
        if (progressEvent.total && options?.onProgress) {
          const progress = Math.round((progressEvent.loaded * 100) / progressEvent.total)
          options.onProgress(progress)
        }
      },
    })
    return response.data
  },

  async getStatus(documentId: string): Promise<{
    document_id: string
    status: string
    document_type: string | null
    display_name: string | null
    original_file_name: string | null
    error_message: string | null
    created_at: string
    updated_at: string
    processed_at: string | null
  }> {
    const response = await api.get(`/documents/${documentId}/status`)
    return response.data
  },

  async list(params: {
    page?: number
    limit?: number
    status?: string
    document_type?: string
    q?: string
    created_from?: string
    created_to?: string
    activity?: 'parsed' | 'extracted' | 'unparsed'
  } = {}): Promise<DocumentListResponse> {
    const response = await api.get<DocumentListResponse>('/documents/', { params })
    return response.data
  },

  async get(documentId: string): Promise<Document> {
    const response = await api.get<Document>(`/documents/${documentId}`)
    return response.data
  },

  async delete(documentId: string): Promise<{ document_id: string; message: string }> {
    const response = await api.delete(`/documents/${documentId}`)
    return response.data
  },

  /** 原件某一页的 PNG。Word 返回 409，页或原件不存在返回 404。 */
  async fetchPageImage(documentId: string, pageNo: number, signal?: AbortSignal, width?: number): Promise<{ blob: Blob; pageCount: number | null }> {
    const response = await api.get(`/documents/${documentId}/pages/${pageNo}/image`, {
      responseType: 'blob',
      signal,
      params: width ? { width } : undefined,
    })
    return { blob: response.data, pageCount: Number(response.headers['x-page-count']) || null }
  },

  async download(documentId: string, filename?: string): Promise<void> {
    const response = await api.get(`/documents/${documentId}/download`, {
      responseType: 'blob',
    })
    
    const contentDisposition = response.headers['content-disposition']
    let downloadFilename = filename || 'document'
    if (contentDisposition) {
      const filenameMatch = contentDisposition.match(/filename\*?=(?:UTF-8'')?["']?([^"';\n]+)["']?/i)
      if (filenameMatch) {
        downloadFilename = decodeURIComponent(filenameMatch[1])
      }
    }
    
    const blob = new Blob([response.data])
    const url = window.URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = downloadFilename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    window.URL.revokeObjectURL(url)
  },

  async rename(
    documentId: string,
    displayName: string
  ): Promise<{ success: boolean; message: string; display_name: string }> {
    const response = await api.put(`/documents/${documentId}/rename`, {
      display_name: displayName,
    })
    return response.data
  },
}
