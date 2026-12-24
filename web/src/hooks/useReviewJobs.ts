import { useQueries } from '@tanstack/react-query'
import type { ReviewRunState } from '@/lib/review'
import { isActiveJob } from '@/lib/workbench'
import { getJob } from '@/services/jobs'
import { reviewService } from '@/services/review'

/** 提交出去的一个审核任务：一起审时一项带全部文档，分开审时一份文档一项。 */
export interface ReviewEntry {
  documents: { documentId: string; name: string }[]
  /** 提交时的内容指纹。 */
  basis?: string
  /** 提交失败的没有任务号，只有原因。 */
  jobId?: string
  error?: string
}

/** 这一轮各个任务的状态和结果。 */
export function useReviewJobs(entries: ReviewEntry[]) {
  const jobs = useQueries({
    queries: entries.map((entry) => ({
      queryKey: ['review-job', entry.jobId ?? entry.documents[0]?.documentId],
      queryFn: () => getJob(entry.jobId!),
      enabled: !!entry.jobId,
      refetchInterval: (query: { state: { status: string; data?: Awaited<ReturnType<typeof getJob>> } }) =>
        query.state.status === 'error' ? 3000 : query.state.data && !isActiveJob(query.state.data) ? false : 1500,
    })),
  })
  const results = useQueries({
    queries: entries.map((entry, index) => ({
      queryKey: ['review-result', entry.jobId ?? entry.documents[0]?.documentId],
      queryFn: () => reviewService.getResult(entry.jobId!),
      enabled: !!entry.jobId && jobs[index]?.data?.status === 'completed',
      retry: false,
    })),
  })

  return entries.map((entry, index) => {
    const jobQuery = jobs[index]
    const job = jobQuery.data
    const state: ReviewRunState = !entry.jobId ? 'failed'
      : !job || isActiveJob(job) ? 'active'
        : job.status === 'completed' ? 'done' : 'failed'
    return {
      entry,
      state,
      stage: job?.stage,
      error: entry.error || job?.error || undefined,
      pollFailed: jobQuery.isError,
      result: results[index],
    }
  })
}

export type ReviewRow = ReturnType<typeof useReviewJobs>[number]
