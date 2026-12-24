import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { confirm } from '@/components/ui/confirmStore'
import type { Pane } from '@/components/document/SplitView'
import { documentKeys } from '@/hooks/useDocuments'
import { getApiErrorMessage } from '@/lib/apiError'
import { uploadGroups } from '@/lib/filePolicy'
import { readPlaygroundPrefill } from '@/lib/playgroundPrefill'
import * as work from '@/lib/workFiles'
import { documentDisplayName } from '@/lib/workbench'
import { documentsService } from '@/services/documents'
import { parseService } from '@/services/parse'
import type { ProcessingJob } from '@/types'

function uploadFailure(error: unknown): string {
  if (isAxiosError(error) && (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT')) return '上传等待超时，请先检查文档列表，再决定是否重试。'
  if (isAxiosError(error) && error.code === 'ERR_NETWORK') return '上传时网络连接中断，请先检查文档列表，再决定是否重试。'
  return getApiErrorMessage(error, '文档上传失败，请稍后重试')
}

async function documentName(documentId: string): Promise<string> {
  const status = await documentsService.getStatus(documentId)
  return documentDisplayName(status) || `文档 ${documentId.slice(0, 8)}`
}

export type WorkVerb = '解析' | '抽取' | '分类' | '拆分' | '审核'

/** 能力页正在处理的文件：上传、挑已有文档、轮询任务、按地址恢复。 */
export function useWorkFiles({ verb, address, onJobOpened }: {
  verb: WorkVerb
  /** 地址里跟着选中项走的参数；'none' 表示 ?job= 由页面自己管（一次任务含多份文件）。 */
  address: 'doc' | 'job' | 'none'
  /** 从 ?job= 打开一次任务之后。 */
  onJobOpened?: (job: ProcessingJob, markBasis: (basis: string) => void) => void
}) {
  const [state, setState] = useState(work.EMPTY_WORK)
  const [rejected, setRejected] = useState<string[]>([])
  // 手机上左右只显示一边：没有文件时停在上传那边，有了文件转到设置。
  const [pane, setPane] = useState<Pane>('source')
  const [searchParams, setSearchParams] = useSearchParams()
  const restored = useRef(false)
  const queryClient = useQueryClient()

  const { files } = state
  const selected = files.find((file) => file.key === state.selected) ?? null

  const [hadFiles, setHadFiles] = useState(false)
  if (hadFiles !== files.length > 0) {
    setHadFiles(files.length > 0)
    setPane(files.length > 0 ? 'content' : 'source')
  }

  const runningIds = files.flatMap((file) => (file.status === 'running' && file.jobId ? [file.jobId] : []))
  const jobsQuery = useQuery({
    queryKey: ['work-jobs', runningIds.join(',')],
    queryFn: async () => {
      // 各查各的：一个任务查不到，不耽误其余的更新状态
      const found = await Promise.allSettled(runningIds.map((id) => parseService.getJob(id)))
      const jobs = found.flatMap((item) => (item.status === 'fulfilled' ? [item.value] : []))
      if (!jobs.length && found[0]?.status === 'rejected') throw found[0].reason
      return jobs
    },
    enabled: runningIds.length > 0,
    refetchInterval: (query) => {
      if (query.state.status === 'error') return 3000
      return query.state.data?.some((job) => job.status === 'queued' || job.status === 'processing') ? 1500 : false
    },
  })

  useEffect(() => {
    const jobs = jobsQuery.data
    if (!jobs) return
    setState((current) => work.applyJobs(current, jobs))
    // 抽取也会解析文档，任何任务做完都可能换了解析结果。
    for (const job of jobs) {
      if (job.status === 'completed') void queryClient.invalidateQueries({ queryKey: ['parse-result', job.document_ids?.[0]] })
    }
  }, [jobsQuery.data, queryClient])

  useEffect(() => {
    if (restored.current) return
    restored.current = true
    const jobId = address === 'none' ? null : searchParams.get('job')
    const { documentIds } = readPlaygroundPrefill(searchParams)
    // 带 job 的地址由任务决定选中哪份文件。
    void (async () => {
      if (jobId) {
        const job = await parseService.getJob(jobId)
        const jobDocument = job.document_ids?.[0]
        if (!jobDocument) return
        const name = await documentName(jobDocument).catch(() => `文档 ${jobDocument.slice(0, 8)}`)
        setState((current) => work.openJobFile(current, {
          key: `job-${jobId}`, name, documentId: jobDocument, jobId, status: work.jobFileStatus(job.status), error: job.error || undefined,
        }))
        onJobOpened?.(job, (basis) => setState((current) => work.updateFile(current, `job-${jobId}`, { basis })))
      } else if (documentIds.length) {
        // 个别打不开的跳过，其余照常列出。
        const found = await Promise.allSettled(documentIds.map(async (documentId) => ({ documentId, name: await documentName(documentId) })))
        setState((current) => work.addDocuments(current, found.flatMap((item) => (item.status === 'fulfilled' ? [item.value] : []))))
      }
    })().catch(() => undefined)
  }, [address, searchParams, onJobOpened])

  const addressValue = address === 'doc' ? selected?.documentId : selected?.jobId
  useEffect(() => {
    if (address === 'none' || !addressValue || searchParams.get(address) === addressValue) return
    // 任务地址单独成立，不带着模板和文档参数。
    const next = new URLSearchParams(address === 'job' ? undefined : searchParams)
    next.set(address, addressValue)
    setSearchParams(next, { replace: true })
  }, [address, addressValue, searchParams, setSearchParams])

  const upload = async (incoming: File[], merge: boolean) => {
    const { groups, rejected: refused } = uploadGroups(incoming, merge)
    setRejected(refused)
    const batch = Date.now()
    // 先全部列出来再逐份上传，看得到还差几份。同一批里可能有重名文件，key 里带上序号。
    const queued = groups.map((group, index) => ({
      group,
      key: `${batch}-${index}-${group[0].name}`,
      name: group.length > 1 ? `${group.map((file) => file.name).join(' + ')}（${group.length} 个文件合并）` : group[0].name,
    }))
    setState((current) => work.queueFiles(current, queued))
    for (const { key, group } of queued) {
      try {
        const uploaded = await documentsService.upload(group)
        setState((current) => work.updateFile(current, key, { status: 'ready', documentId: uploaded.document_id }))
        void queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
      } catch (error) {
        setState((current) => work.updateFile(current, key, { status: 'upload-failed', error: uploadFailure(error) }))
        // 手机上转回文件那边，看得到原因。
        setPane('source')
      }
    }
  }

  const remove = async (key: string) => {
    const file = files.find((item) => item.key === key)
    if (!file) return
    if (file.status === 'running' && !(await confirm({ title: '移除这个文件', message: `它还在${verb}，移除后任务会继续跑完，可以在任务记录里查看。`, confirmText: '移除' }))) return
    setState((current) => work.removeFile(current, key))
    // 地址里还指着它的话一起去掉，刷新后不会又冒出来。
    const next = new URLSearchParams(searchParams)
    if (file.documentId && next.getAll('doc').includes(file.documentId)) {
      const rest = next.getAll('doc').filter((id) => id !== file.documentId)
      next.delete('doc')
      rest.forEach((id) => next.append('doc', id))
    }
    const listed = next.get('documents')?.split(',') ?? []
    if (file.documentId && listed.includes(file.documentId)) {
      const rest = listed.filter((id) => id !== file.documentId)
      if (rest.length) next.set('documents', rest.join(','))
      else next.delete('documents')
    }
    if (file.jobId && next.get('job') === file.jobId) next.delete('job')
    if (next.toString() !== searchParams.toString()) setSearchParams(next, { replace: true })
  }

  return {
    files,
    selected,
    select: (key: string) => setState((current) => ({ ...current, selected: key })),
    remove,
    upload,
    addDocuments: (documents: { documentId: string; name: string }[]) => setState((current) => work.addDocuments(current, documents)),
    startJobs: (submitted: { documentId: string; jobId: string }[], basis?: string) => setState((current) => work.startJobs(current, submitted, basis)),
    failSubmits: (failed: { documentId: string; error: string }[]) => setState((current) => work.failSubmits(current, failed)),
    rejected,
    pollFailed: jobsQuery.isError,
    pane,
    setPane,
  }
}
