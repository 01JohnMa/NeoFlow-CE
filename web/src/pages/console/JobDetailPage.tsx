import { useMemo, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { getJob, getParseResult } from '@/services/jobs'
import { extractService, type SourceFocus } from '@/services/extract'
import { sortingService } from '@/services/sorting'
import { ClassifyResultView } from '@/components/sorting/ClassifyResultView'
import { SplitResultView } from '@/components/sorting/SplitResultView'
import { documentsService } from '@/services/documents'
import { useJobLabels } from '@/hooks/useJobLabels'
import { usePageChrome } from '@/components/layout/pageChrome'
import { ApiAlert } from '@/components/console/feedback'
import { RowsSkeleton } from '@/components/ui/empty-state'
import { PageViewer } from '@/components/document/PageViewer'
import { SplitView, type Pane } from '@/components/document/SplitView'
import { ExtractResultView } from '@/components/extract/ExtractResultView'
import { PageContent } from '@/components/parse-playground/PageContent'
import { buttonClass } from '@/components/ui/button'
import { Notice } from '@/components/ui/notice'
import { Steps } from '@/components/ui/steps'
import { StatusBadge } from '@/components/ui/status-badge'
import { getApiErrorStatus } from '@/lib/apiError'
import { buildResult, findField, locatableFields } from '@/lib/extractResult'
import { capabilityLabel, formatDuration, isActiveJob, jobCapability, jobDurationMs, jobSteps, moreDocumentsText } from '@/lib/workbench'
import { cn, formatDate } from '@/lib/utils'

export function JobDetailPage() {
  const { id = '' } = useParams()
  const [page, setPage] = useState<number | null>(null)
  const [pane, setPane] = useState<Pane>('content')
  const [blockId, setBlockId] = useState<string | null>(null)
  // 还没点过时，从结果表带来的 ?field= 决定先看哪个字段。
  const [chosen, setFocus] = useState<SourceFocus | null>(null)
  const [params] = useSearchParams()
  const linkedPath = params.get('field')
  const labels = useJobLabels()

  const job = useQuery({
    queryKey: ['job', id],
    queryFn: () => getJob(id),
    enabled: !!id,
    refetchInterval: (query) => (query.state.data && isActiveJob(query.state.data) ? 2000 : false),
  })
  const capability = job.data ? jobCapability(job.data) : 'other'
  const documentId = job.data?.document_ids?.[0]
  const sorts = capability === 'classify' || capability === 'split'
  const status = useQuery({
    queryKey: ['job-document', documentId],
    queryFn: () => documentsService.getStatus(documentId!),
    enabled: !!documentId,
  })
  const fileName = status.data?.display_name || status.data?.original_file_name || labels.documentName(documentId)
  const title = documentId ? `${fileName}${job.data ? moreDocumentsText(job.data) : ''}` : '任务'
  const crumbs = useMemo(() => [{ label: '任务记录', to: '/jobs' }, { label: title }], [title])
  const actions = useMemo(() => (
    <>
      {documentId && <Link to={`/documents/${documentId}`} className={cn(buttonClass({ variant: 'secondary' }), 'hidden sm:inline-flex')}>打开文档</Link>}
      {capability !== 'other' && <Link to={`/${capability}?job=${id}`} className={buttonClass({ variant: 'secondary' })}>在{capabilityLabel(capability)}页打开</Link>}
    </>
  ), [documentId, capability, id])
  usePageChrome(title, crumbs, actions)
  const parsed = useQuery({
    queryKey: ['job-parse', id, job.data?.status],
    queryFn: async () => {
      try { return await getParseResult(id) } catch (error) {
        if (getApiErrorStatus(error) === 404) return null
        throw error
      }
    },
    enabled: !!job.data && capability !== 'extract' && capability !== 'review' && capability !== 'compare' && !sorts,
    retry: false,
  })
  const extracted = useQuery({
    queryKey: ['job-extract', id, job.data?.status],
    queryFn: async () => {
      try { return await extractService.getJobResult(id) } catch (error) {
        if (getApiErrorStatus(error) === 404) return null
        throw error
      }
    },
    enabled: !!job.data && capability === 'extract',
    retry: false,
  })

  const sorted = useQuery({
    queryKey: ['sorting-result', id, job.data?.status],
    queryFn: () => sortingService.getResult(id),
    enabled: !!job.data && sorts,
    retry: false,
  })

  const linked = useMemo<SourceFocus | null>(() => {
    if (!linkedPath || !extracted.data) return null
    const { data, view, engine } = extracted.data
    const field = findField(buildResult(data, view, engine).flatMap((section) => section.fields), linkedPath)
    const [source] = field ? locatableFields([field]) : []
    return source ? { jobId: id, page: source.pages[0], path: source.path } : null
  }, [linkedPath, extracted.data, id])
  const focus = chosen ?? linked

  if (job.isLoading) return <div className="px-4 md:px-8"><RowsSkeleton /></div>
  if (job.isError) return <div className="px-4 md:px-8"><ApiAlert error={job.error} fallback="任务不存在或无权查看" onRetry={() => void job.refetch()} /></div>
  if (!job.data) return null

  const pages = parsed.data?.pages ?? []
  const shownPage = page ?? linked?.page ?? pages[0]?.page_no ?? 1
  const current = pages.find((item) => item.page_no === shownPage) ?? null
  const templateName = labels.templateName(job.data)
  const steps = jobSteps(job.data, capability)
  const resultLoading = parsed.isLoading || extracted.isLoading || sorted.isLoading
  const showPage = (target: number) => { setPage(target); setPane('source') }

  const source = documentId ? (
    <PageViewer
      key={documentId}
      documentId={documentId}
      fileName={fileName}
      page={shownPage}
      pageCount={pages.length ? Math.max(...pages.map((item) => item.page_no)) : sorted.data?.result.page_count ?? null}
      onPageChange={(next) => { setPage(next); setBlockId(null) }}
      parsePage={current}
      selectedBlockId={blockId}
      onSelectBlock={setBlockId}
      evidence={focus}
    />
  ) : <p className="p-6 text-center text-sm text-text-muted">这个任务没有关联文档。</p>

  return (
    <SplitView pane={pane} onPaneChange={setPane} source={source}>
      <div className="min-h-0 flex-1 overflow-auto p-5">
        <p className="mb-5 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-text-secondary">
          {job.data.status !== 'completed' && <StatusBadge status={job.data.status} />}
          <span className="font-medium text-text-primary">{capability === 'extract' ? templateName : capabilityLabel(capability)}</span>
          {(sorts || capability === 'review') && <span>{templateName}</span>}
          <span className="tabular-nums">{formatDate(job.data.created_at)}</span>
          {job.data.status === 'completed' && <span className="tabular-nums">用时 {formatDuration(jobDurationMs(job.data))}</span>}
        </p>
        {job.data.status !== 'completed' && job.data.status !== 'failed' && (
          <Steps label="任务进度" className="mb-5" steps={steps.map((step) => step.label)} current={steps.findIndex((step) => step.state === 'current')} />
        )}
        {job.data.error && <Notice tone="error" className="mb-5">{job.data.error}</Notice>}
        {resultLoading && <RowsSkeleton />}
        {parsed.isError && <ApiAlert error={parsed.error} fallback="解析结果加载失败" onRetry={() => void parsed.refetch()} />}
        {current && <PageContent page={current} selectedBlockId={blockId} onSelectBlock={setBlockId} />}
        {sorted.isError && <ApiAlert error={sorted.error} fallback={`${capabilityLabel(capability)}结果加载失败`} onRetry={() => void sorted.refetch()} />}
        {sorted.data?.capability === 'classify' && <ClassifyResultView result={sorted.data.result} onShowPage={showPage} />}
        {sorted.data?.capability === 'split' && <SplitResultView key={id} jobId={id} documentId={sorted.data.document_id} result={sorted.data.result} savable={sorted.data.savable} currentPage={shownPage} onShowPage={showPage} />}
        {extracted.isError && <ApiAlert error={extracted.error} fallback="抽取结果加载失败" onRetry={() => void extracted.refetch()} />}
        {extracted.data && (
          <ExtractResultView
            data={extracted.data.data}
            view={extracted.data.view}
            engine={extracted.data.engine}
            fileName={fileName}
            activePath={focus?.path}
            onLocate={(field, target) => {
              setPage(target)
              setFocus({ jobId: id, page: target, path: field.path })
              setPane('source')
            }}
          />
        )}
        {capability === 'review' && job.data.status === 'completed' && (
          <Notice action={<Link to={`/review?job=${id}`} className="shrink-0 font-medium text-primary-700 hover:underline">看审核结果</Link>}>审核结果在审核页查看。</Notice>
        )}
        {capability === 'compare' && job.data.status === 'completed' && (
          <Notice action={<Link to={`/compare?job=${id}`} className="shrink-0 font-medium text-primary-700 hover:underline">看比对结果</Link>}>比对结果在比对页查看。</Notice>
        )}
        {!current && !extracted.data && !sorted.data && !resultLoading && !((capability === 'review' || capability === 'compare') && job.data.status === 'completed') && <p className="py-8 text-center text-sm text-text-secondary">{isActiveJob(job.data) ? '结果出来后显示在这里。' : '这个任务没有可展示的结果。'}</p>}
        <details className="mt-8">
          <summary className="w-fit cursor-pointer text-sm text-text-muted">排查用的编号</summary>
          <p className="mt-2 break-all font-mono text-xs text-text-muted">任务 {job.data.job_id}</p>
          {job.data.configuration_revision_id && <p className="break-all font-mono text-xs text-text-muted">修订 {job.data.configuration_revision_id}</p>}
          {job.data.platform_invocation_id && <p className="break-all font-mono text-xs text-text-muted">平台调用 {job.data.platform_invocation_id}</p>}
          <pre className="mt-1 whitespace-pre-wrap break-all font-mono text-xs">{JSON.stringify(job.data.execution_spec ?? {}, null, 2)}</pre>
        </details>
      </div>
    </SplitView>
  )
}
