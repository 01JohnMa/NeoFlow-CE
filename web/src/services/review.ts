import api from './api'
import { getApiErrorStatus } from '@/lib/apiError'
import { dispositionFileName, downloadBlob } from '@/lib/resultExport'
import type { Check, Decision, Decisions, DecisionStatus, ReviewDocument, ReviewResult, ReviewRules } from '@/lib/review'

export interface ReviewTemplate {
  id: string
  name: string
  code: string
  rules: ReviewRules
}

export interface ReviewStarter {
  id: string
  name: string
  description: string
  rules: ReviewRules
}

export interface StoredReview {
  job_id: string
  result: ReviewResult
  rules: ReviewRules
  template: { code: string; name: string } | null
  documents: { document_id: string; display_name: string; label: string | null }[]
  decisions: Decisions
}

export interface DraftedCheck extends Check {
  source: { page: number; quote: string; box: number[] | null }
}

export interface DraftedChecks {
  checks: DraftedCheck[]
  /** 原文里找不到依据、没有列出的条数。 */
  dropped: number
}

/** 下载请求的报错正文也是二进制，转回 JSON 才读得到原因。 */
async function readBlobError(error: unknown): Promise<unknown> {
  const response = (error as { response?: { data?: unknown } }).response
  if (response?.data instanceof Blob) {
    response.data = await response.data.text().then(JSON.parse).catch(() => undefined)
  }
  return error
}

/** 模板没改过就只传编码，改过或没用模板就把审核点整份带上。 */
export type ReviewSource = { templateCode: string } | { rules: ReviewRules }

export function reviewFormFields(source: ReviewSource, documents: ReviewDocument[]): Record<string, string> {
  const fields: Record<string, string> = {}
  if (documents.some((item) => item.label)) fields.labels = JSON.stringify(documents.map((item) => item.label))
  if ('templateCode' in source) return { ...fields, template_code: source.templateCode }
  fields.checks = JSON.stringify(source.rules.checks)
  if (source.rules.instructions) fields.instructions = source.rules.instructions
  if (source.rules.document_labels?.length) fields.document_labels = JSON.stringify(source.rules.document_labels)
  return fields
}

export const reviewService = {
  async listTemplates(): Promise<ReviewTemplate[]> {
    const { data } = await api.get<ReviewTemplate[]>('/tenants/me/templates', { params: { type: 'review' } })
    return data
  },

  async library(): Promise<ReviewStarter[]> {
    const { data } = await api.get<{ success: boolean; data: ReviewStarter[] }>('/review-library')
    return data.data
  },

  /** 这些文档一起算一次审核，返回任务编号。 */
  async submit(documents: ReviewDocument[], source: ReviewSource): Promise<string> {
    const body = new FormData()
    for (const { documentId } of documents) body.append('document_ids', documentId)
    for (const [key, value] of Object.entries(reviewFormFields(source, documents))) body.append(key, value)
    const { data } = await api.post<{ id: string }>('/v1/review-jobs', body, { headers: { 'Content-Type': 'multipart/form-data' } })
    return data.id
  },

  /** 一份文档一个任务，逐份提交；个别失败不影响其余。 */
  async submitEach(documents: ReviewDocument[], source: ReviewSource) {
    const results: { documentId: string; jobId?: string; error?: unknown }[] = []
    for (const document of documents) {
      try {
        results.push({ documentId: document.documentId, jobId: await reviewService.submit([document], source) })
      } catch (error) {
        results.push({ documentId: document.documentId, error })
      }
    }
    return results
  },

  /** 从制度、范本或检查表起草审核点；文档要已经解析过，否则服务端回 409。 */
  async draftChecks(documentId: string): Promise<DraftedChecks> {
    const { data } = await api.post<{ success: boolean; data: DraftedChecks }>(
      '/review-drafts',
      { document_id: documentId },
      { timeout: 300_000 },
    )
    return data.data
  },

  /** 下载带批注的原件。 */
  async downloadAnnotated(jobId: string, documentId: string, fallbackName: string): Promise<void> {
    try {
      const response = await api.get<Blob>(`/jobs/${jobId}/review-annotated/${documentId}`, { responseType: 'blob', timeout: 300_000 })
      downloadBlob(dispositionFileName(response.headers['content-disposition']) ?? fallbackName, response.data)
    } catch (error) {
      throw await readBlobError(error)
    }
  },

  /** 还没有结果时返回 null。 */
  async getResult(jobId: string): Promise<StoredReview | null> {
    try {
      const { data } = await api.get<{ success: boolean; data: StoredReview }>(`/jobs/${jobId}/review-result`)
      return data.data
    } catch (error) {
      if (getApiErrorStatus(error) === 404) return null
      throw error
    }
  },

  async decide(jobId: string, checkNo: number, status: DecisionStatus, note: string): Promise<Decision> {
    const { data } = await api.put<{ success: boolean; data: Decision }>(
      `/jobs/${jobId}/review-decisions/${checkNo}`,
      { status, note: note.trim() || null },
    )
    return data.data
  },

  async withdraw(jobId: string, checkNo: number): Promise<void> {
    await api.delete(`/jobs/${jobId}/review-decisions/${checkNo}`)
  },
}
