import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog } from '@/components/ui/dialog'
import { RowsSkeleton } from '@/components/ui/empty-state'
import { FileDrop } from '@/components/ui/file-drop'
import { SearchInput } from '@/components/ui/input'
import { Notice } from '@/components/ui/notice'
import { Spinner } from '@/components/ui/spinner'
import { documentKeys } from '@/hooks/useDocuments'
import { describeApiError, getApiErrorMessage, getApiErrorStatus } from '@/lib/apiError'
import { ACCEPT_EXTENSIONS, fileProblem } from '@/lib/filePolicy'
import { SEVERITY_LABELS, type Check } from '@/lib/review'
import { documentDisplayName } from '@/lib/workbench'
import { documentsService } from '@/services/documents'
import { getJob } from '@/services/jobs'
import { parseService } from '@/services/parse'
import { reviewService, type DraftedChecks } from '@/services/review'

type Step =
  | { kind: 'pick' }
  | { kind: 'working'; message: string }
  | ({ kind: 'drafted'; name: string; chosen: ReadonlySet<number> } & DraftedChecks)

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

/** 从制度、范本或检查表起草审核点：选文档，没解析过的先解析，勾好再放进清单。 */
export function DraftChecksDialog({ onAdd, onReplace, onClose }: {
  onAdd: (checks: Check[]) => void
  /** 用户不肯换掉自己写的内容时返回 false。 */
  onReplace: (checks: Check[]) => Promise<boolean>
  onClose: () => void
}) {
  const [step, setStep] = useState<Step>({ kind: 'pick' })
  const [error, setError] = useState('')
  const [search, setSearch] = useState('')
  const [keyword, setKeyword] = useState('')
  const alive = useRef(true)
  const queryClient = useQueryClient()

  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])

  useEffect(() => {
    const timer = window.setTimeout(() => setKeyword(search.trim()), 300)
    return () => window.clearTimeout(timer)
  }, [search])

  const params = { page: 1, limit: 20, q: keyword || undefined }
  const documentsQuery = useQuery({
    queryKey: documentKeys.list(params),
    queryFn: () => documentsService.list(params),
    enabled: step.kind === 'pick',
    staleTime: 15000,
  })
  const documents = documentsQuery.data?.items ?? []

  const working = (message: string) => setStep({ kind: 'working', message })
  const fail = (message: string) => {
    setError(message)
    setStep({ kind: 'pick' })
  }

  /** 解析完返回 true；关掉弹窗或解析失败返回 false。 */
  const parse = async (documentId: string) => {
    working('正在解析文档，页数多时要几分钟…')
    const { job_ids: [jobId] } = await parseService.createJobs({ document_ids: [documentId] })
    for (let misses = 0; alive.current;) {
      await wait(1500)
      try {
        const job = await getJob(jobId)
        misses = 0
        if (job.status === 'completed') return true
        if (job.status === 'failed') {
          fail(job.error || '解析失败，换一份文档再试')
          return false
        }
      } catch (cause) {
        // 偶尔查不到状态不算失败
        if (++misses >= 5) throw cause
      }
    }
    return false
  }

  const draft = async (documentId: string, name: string) => {
    working('正在起草审核点…')
    let drafted: DraftedChecks
    try {
      drafted = await reviewService.draftChecks(documentId)
    } catch (cause) {
      // 409：还没有解析好的结果
      if (getApiErrorStatus(cause) !== 409) throw cause
      if (!(await parse(documentId))) return
      working('正在起草审核点…')
      drafted = await reviewService.draftChecks(documentId)
    }
    setStep({ kind: 'drafted', name, ...drafted, chosen: new Set(drafted.checks.map((_, index) => index)) })
  }

  const start = async (work: () => Promise<void>) => {
    setError('')
    try {
      await work()
    } catch (cause) {
      fail(describeApiError(cause, '起草失败，请稍后重试'))
    }
  }

  const upload = ([file]: File[]) => {
    const problem = fileProblem(file)
    if (problem) {
      setError(`${file.name}：${problem}`)
      return
    }
    void start(async () => {
      working('正在上传…')
      const uploaded = await documentsService.upload(file)
      void queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
      if (alive.current) await draft(uploaded.document_id, file.name)
    })
  }

  const chosen = step.kind === 'drafted' ? step.checks.filter((_, index) => step.chosen.has(index)) : []
  const picked = (): Check[] => chosen.map(({ name, requirement, severity }) => ({ name, requirement, severity }))

  return (
    <Dialog
      title="从制度或范本起草"
      size="lg"
      closeOn="button"
      onClose={onClose}
      footer={step.kind === 'drafted' && step.checks.length > 0 ? (
        <>
          <Button variant="secondary" disabled={!chosen.length} onClick={() => void onReplace(picked()).then((done) => { if (done) onClose() })}>替换清单</Button>
          <Button disabled={!chosen.length} onClick={() => { onAdd(picked()); onClose() }}>加到清单</Button>
        </>
      ) : undefined}
    >
      <div className="space-y-3 text-sm">
        {error && <Notice tone="error">{error}</Notice>}
        {step.kind === 'pick' && (
          <>
            <FileDrop compact multiple={false} accept={ACCEPT_EXTENSIONS} onFiles={upload} />
            <SearchInput aria-label="搜索文档" placeholder="或者选已上传的文档" value={search} onChange={(event) => setSearch(event.target.value)} />
            {documentsQuery.isLoading ? <RowsSkeleton /> : documentsQuery.isError ? (
              <Notice tone="error" action={<Button variant="secondary" size="sm" onClick={() => void documentsQuery.refetch()}>重试</Button>}>
                文档列表加载失败：{getApiErrorMessage(documentsQuery.error, '请稍后重试')}
              </Notice>
            ) : documents.length === 0 ? (
              <p className="text-text-secondary">{keyword ? '没有匹配的文档。' : '还没有文档，在上面选文件上传。'}</p>
            ) : (
              <ul className="divide-y divide-border-default">
                {documents.map((doc) => {
                  const name = documentDisplayName(doc) || `文档 ${doc.id.slice(0, 8)}`
                  return (
                    <li key={doc.id}>
                      <Button variant="ghost" className="h-auto w-full min-w-0 justify-start px-1 py-2 text-left font-normal text-text-primary" title={name} onClick={() => void start(() => draft(doc.id, name))}>
                        <span className="min-w-0 truncate">{name}</span>
                      </Button>
                    </li>
                  )
                })}
              </ul>
            )}
          </>
        )}
        {step.kind === 'working' && <p role="status" className="flex items-center gap-2 py-4 text-text-secondary"><Spinner />{step.message}</p>}
        {step.kind === 'drafted' && (
          <>
            {step.dropped > 0 && <Notice tone="warning">有 {step.dropped} 条在原文里找不到依据，没有列出</Notice>}
            {!step.checks.length ? (
              <Notice action={<Button variant="secondary" size="sm" onClick={() => setStep({ kind: 'pick' })}>换一份文档</Button>}>没有从「{step.name}」里起草出审核点。</Notice>
            ) : (
              <>
                <Checkbox
                  label={`全选（${chosen.length}/${step.checks.length}）`}
                  checked={chosen.length === step.checks.length}
                  onChange={(event) => setStep({ ...step, chosen: new Set(event.target.checked ? step.checks.map((_, index) => index) : []) })}
                />
                <ul className="divide-y divide-border-default border-t border-border-default">
                  {step.checks.map((check, index) => (
                    <li key={index}>
                      <Checkbox
                        className="flex w-full items-start py-2"
                        checked={step.chosen.has(index)}
                        onChange={() => {
                          const next = new Set(step.chosen)
                          if (!next.delete(index)) next.add(index)
                          setStep({ ...step, chosen: next })
                        }}
                        label={(
                          <span className="min-w-0 flex-1 space-y-1">
                            <span className="flex flex-wrap items-baseline gap-x-2">
                              <span className="min-w-0 break-words font-medium">{check.name}</span>
                              <span className="text-xs text-text-muted">严重程度{SEVERITY_LABELS[check.severity]}</span>
                            </span>
                            {check.requirement && <span className="block break-words text-text-secondary">{check.requirement}</span>}
                            <span className="block whitespace-pre-wrap break-words">
                              <span className="rounded-sm bg-evidence px-1">{check.source.quote}</span>
                              <span className="ml-1 whitespace-nowrap text-xs text-text-muted">第 {check.source.page} 页</span>
                            </span>
                          </span>
                        )}
                      />
                    </li>
                  ))}
                </ul>
              </>
            )}
          </>
        )}
      </div>
    </Dialog>
  )
}
