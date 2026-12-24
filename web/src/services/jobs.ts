import { api } from './api'
import type { ParseResult, ParseResultResponse, ProcessingJob } from '@/types'

export interface ListJobsParams {
  document_id?: string
  configuration_revision_id?: string
  created_by?: string
  capability?: string
  status?: string
  created_from?: string
  limit?: number
  offset?: number
}

export async function listJobs(params: ListJobsParams = {}): Promise<ProcessingJob[]> {
  const { data } = await api.get<{ success: boolean; data: ProcessingJob[] }>('/jobs', { params })
  return data.data || []
}

/** total 按筛选条件计数，不受分页限制。 */
export async function listJobsPage(params: ListJobsParams): Promise<{ data: ProcessingJob[]; total?: number }> {
  const { data } = await api.get<{ success: boolean; data: ProcessingJob[]; total?: number }>('/jobs', { params })
  return { data: data.data || [], total: data.total }
}

export async function getJob(jobId: string): Promise<ProcessingJob> {
  const { data } = await api.get<ProcessingJob>(`/jobs/${jobId}`)
  return data
}

export async function getParseResult(jobId: string): Promise<ParseResult> {
  const { data } = await api.get<ParseResultResponse>(`/jobs/${jobId}/parse-result`)
  return data.data
}
