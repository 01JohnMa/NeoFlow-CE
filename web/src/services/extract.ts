import type { ExtractResultView } from '@/types/extractSchema'
import api from './api'
import type { ProcessingJob } from '@/types'

export interface CreateExtractJobsPayload {
  template_code: string
  document_ids: string[]
}

export interface CreateExtractJobsResult {
  job_ids: string[]
  template_code: string
  revision_id: string | null
  mode: 'published'
}

export interface ExtractEngine {
  name?: string
  target?: string
  schema_source?: string
  schema_hash?: string
  prompt_version?: string
  attempts?: number
  usage?: {
    requests?: number
    input_tokens?: number | null
    output_tokens?: number | null
  }
  [key: string]: unknown
}

export interface GroundingRef {
  page_no: number
  block_id: string
  block_type?: string | null
  /** 页面比例 [x0, y0, x1, y1]，左上角为原点；块级精度。无几何信息时为 null。 */
  bbox: [number, number, number, number] | null
  box_precision: 'block'
  granularity: 'span' | 'block'
  start?: number
  end?: number
  text?: string
  text_truncated?: boolean
}

export interface GroundingField {
  state: 'supported' | 'no_support' | 'unresolved' | null
  reason: string | null
  supports?: GroundingRef[]
  context?: GroundingRef[]
}

/** 正在核对的来源：哪个任务、哪个字段、哪一页。 */
export interface SourceFocus {
  jobId: string
  page: number
  path: string
}

export interface ExtractGroundingResponse {
  success: boolean
  job_id: string
  result_id?: string
  parse_result_id?: string
  grounding:
    | { status: 'unavailable'; reason: string }
    | {
        status: 'available'
        format: string
        coordinate_space: 'page_fraction'
        fields: Record<string, GroundingField>
        pages: Record<string, { width: number; height: number; coordinate_space: string }>
        unmatched: { path: string; block_id: string }[]
        summary: { paths: number; supported: number; supported_with_box: number; unmatched_refs: number }
        list_checks?: {
          path: string
          returned_items: number
          table_rows: number
          tables: string[][]
          status: 'fewer_items_than_table_rows' | 'more_items_than_table_rows' | 'matches'
        }[]
      }
}

export interface ExtractResultResponse {
  success: boolean
  result_id: string
  job_id: string
  data: unknown
  engine?: ExtractEngine | null
  view?: ExtractResultView | null
}

export interface ExtractConfigurationDefinition {
  target?: string
  data_schema?: unknown
  extraction_strategy?: 'full_document' | 'source_page_routed' | 'agentic_source_page_routed'
}

export interface ExtractConfiguration {
  id: string
  name: string
  code: string | null
  status: 'draft' | 'published' | 'archived'
  type: string
  current_revision_id: string | null
  /** Configuration detail is available only in internal administration views. */
  draft_definition?: ExtractConfigurationDefinition | null
  description?: string | null
}

export interface ListExtractJobsParams {
  document_id?: string
  created_by?: string
  limit?: number
  capability?: string
}

export interface ExtractSubmission {
  submitted: { documentId: string; jobId: string }[]
  failed: { documentId: string; error: unknown }[]
}

export const extractService = {
  /** 提交抽取：一次请求为每个文档创建一个 Extract Job */
  async createJobs(payload: CreateExtractJobsPayload): Promise<CreateExtractJobsResult> {
    const { data } = await api.post<{ success: boolean; data: CreateExtractJobsResult }>(
      '/extract/jobs',
      payload,
    )
    return data.data
  },

  /** 一份文档一个任务（后端约束），逐份提交；个别失败不影响其余。 */
  async submitEach(templateCode: string, documentIds: string[]): Promise<ExtractSubmission> {
    const submission: ExtractSubmission = { submitted: [], failed: [] }
    for (const documentId of documentIds) {
      try {
        const { job_ids: [jobId] } = await extractService.createJobs({ template_code: templateCode, document_ids: [documentId] })
        submission.submitted.push({ documentId, jobId })
      } catch (error) {
        submission.failed.push({ documentId, error })
      }
    }
    return submission
  },

  async getJob(jobId: string): Promise<ProcessingJob> {
    const { data } = await api.get<ProcessingJob>(`/jobs/${jobId}`)
    return data
  },

  async listJobs(params: ListExtractJobsParams = {}): Promise<ProcessingJob[]> {
    const { data } = await api.get<{ success: boolean; data: ProcessingJob[] }>('/jobs', {
      params: { capability: 'extract', ...params },
    })
    return data.data || []
  },

  async getDocumentResult(documentId: string): Promise<ExtractResultResponse> {
    const { data } = await api.get<ExtractResultResponse>(
      `/documents/${documentId}/extract-result`,
    )
    return data
  },

  async getJobResult(jobId: string): Promise<ExtractResultResponse> {
    const { data } = await api.get<ExtractResultResponse>(`/jobs/${jobId}/extract-result`)
    return data
  },

  /** 字段来源的页面坐标（读时由证据与解析块坐标拼出）。 */
  async getJobGrounding(jobId: string): Promise<ExtractGroundingResponse> {
    const { data } = await api.get<ExtractGroundingResponse>(`/jobs/${jobId}/extract-grounding`)
    return data
  },
}
