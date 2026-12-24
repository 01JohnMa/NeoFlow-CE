import api from './api'
import type { ClassifyResult, SortKind, SortRules, SplitResult } from '@/lib/sorting'
import { getApiErrorStatus } from '@/lib/apiError'

export interface SortTemplate {
  id: string
  name: string
  code: string
  rules: SortRules
}

export type SortingResult = {
  job_id: string
  document_id: string
  /** 能不能按页存成单独的文档：只有 PDF 可以。 */
  savable: boolean
  rules: SortRules
  template: { code: string; name: string } | null
} & ({ capability: 'classify'; result: ClassifyResult } | { capability: 'split'; result: SplitResult })

export interface SplitDocument {
  document_id: string
  display_name: string
  segment: number
}

/** 模板没改过就只传编码，改过或没用模板就把规则整份带上。 */
export type SortSource = { templateCode: string } | { rules: SortRules }

export function sortFormFields(source: SortSource): Record<string, string> {
  if ('templateCode' in source) return { template_code: source.templateCode }
  const { categories, instructions, max_pages, allow_uncategorized } = source.rules
  const fields: Record<string, string> = { categories: JSON.stringify(categories) }
  if (instructions) fields.instructions = instructions
  if (max_pages) fields.max_pages = String(max_pages)
  if (allow_uncategorized) fields.allow_uncategorized = allow_uncategorized
  return fields
}

export const sortingService = {
  async listTemplates(kind: SortKind): Promise<SortTemplate[]> {
    const { data } = await api.get<SortTemplate[]>('/tenants/me/templates', { params: { type: kind } })
    return data
  },

  async submit(kind: SortKind, documentId: string, source: SortSource): Promise<string> {
    const body = new FormData()
    body.append('document_id', documentId)
    for (const [key, value] of Object.entries(sortFormFields(source))) body.append(key, value)
    const { data } = await api.post<{ id: string }>(`/v1/${kind}-jobs`, body, { headers: { 'Content-Type': 'multipart/form-data' } })
    return data.id
  },

  /** 一份文档一个任务，逐份提交；个别失败不影响其余。 */
  async submitEach(kind: SortKind, documentIds: string[], source: SortSource) {
    const submitted: { documentId: string; jobId: string }[] = []
    const failed: { documentId: string; error: unknown }[] = []
    for (const documentId of documentIds) {
      try {
        submitted.push({ documentId, jobId: await sortingService.submit(kind, documentId, source) })
      } catch (error) {
        failed.push({ documentId, error })
      }
    }
    return { submitted, failed }
  },

  /** 还没有结果时返回 null。 */
  async getResult(jobId: string): Promise<SortingResult | null> {
    try {
      const { data } = await api.get<{ success: boolean; data: SortingResult }>(`/jobs/${jobId}/sorting-result`)
      return data.data
    } catch (error) {
      if (getApiErrorStatus(error) === 404) return null
      throw error
    }
  },

  /** segments 是 result.segments 里的下标；null 表示全部。 */
  async splitDocuments(jobId: string, segments: number[] | null): Promise<SplitDocument[]> {
    const { data } = await api.post<{ success: boolean; data: { documents: SplitDocument[] } }>(
      `/jobs/${jobId}/split-documents`,
      { segments },
      { timeout: 300_000 },
    )
    return data.data.documents
  },
}
