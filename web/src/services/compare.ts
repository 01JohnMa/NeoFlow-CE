import api from './api'
import { getApiErrorStatus } from '@/lib/apiError'
import type { CompareResult } from '@/lib/compare'

export const compareService = {
  /** 顺序就是先后：原来的、新的。返回任务编号。 */
  async submit(beforeId: string, afterId: string): Promise<string> {
    const body = new FormData()
    body.append('document_ids', beforeId)
    body.append('document_ids', afterId)
    const { data } = await api.post<{ id: string }>('/v1/compare-jobs', body, { headers: { 'Content-Type': 'multipart/form-data' } })
    return data.id
  },

  /** 控制台读结果用这条：对外的查询 7 天后失效，旧任务和带 ?job= 的链接就打不开了。还没有结果时返回 null。 */
  async getResult(jobId: string): Promise<CompareResult | null> {
    try {
      const { data } = await api.get<{ success: boolean; data: { result: CompareResult } }>(`/jobs/${jobId}/compare-result`)
      return data.data.result
    } catch (error) {
      if (getApiErrorStatus(error) === 404) return null
      throw error
    }
  },
}
