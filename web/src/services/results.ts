import api from './api'

export interface TemplateResultRow {
  job_id: string
  document_id: string
  document_name: string
  status: 'queued' | 'processing' | 'completed' | 'failed'
  error: string | null
  created_at: string
  /** 只有已完成的行有值。 */
  data: unknown
}

export interface TemplateResultsPage {
  data: TemplateResultRow[]
  total: number
  /** 全部页里排队和处理中的行数。 */
  active: number
}

export async function listTemplateResults(
  code: string, params: { page: number; limit: number; q?: string },
): Promise<TemplateResultsPage> {
  const { data } = await api.get<TemplateResultsPage>(
    `/tenants/me/templates/${encodeURIComponent(code)}/results`, { params },
  )
  return data
}

/** 导出用：翻完全部页。翻页期间有新任务时行会后移，按文档去重。 */
export async function listAllTemplateResults(
  code: string, q: string | undefined, onProgress: (loaded: number, total: number) => void,
): Promise<TemplateResultRow[]> {
  const rows = new Map<string, TemplateResultRow>()
  for (let page = 1; ; page += 1) {
    const { data, total } = await listTemplateResults(code, { page, limit: 100, q })
    for (const row of data) rows.set(row.document_id, row)
    onProgress(rows.size, total)
    if (!data.length || page * 100 >= total) return [...rows.values()]
  }
}
