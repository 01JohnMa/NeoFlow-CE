import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowUpDown } from 'lucide-react'
import { CompareDocuments } from '@/components/compare/CompareDocuments'
import { CompareResultView } from '@/components/compare/CompareResultView'
import type { Pane } from '@/components/document/SplitView'
import { usePageChrome } from '@/components/layout/pageChrome'
import { CodeTabs } from '@/components/playground/CodeTabs'
import { Workspace, type WorkspaceTab } from '@/components/playground/Workspace'
import { Button, buttonClass } from '@/components/ui/button'
import { DescriptionList } from '@/components/ui/description-list'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { Notice } from '@/components/ui/notice'
import { useCompareSlots } from '@/hooks/useCompareSlots'
import { describeApiError, getApiErrorMessage } from '@/lib/apiError'
import { compareCallSnippets } from '@/lib/callSnippets'
import { compareRows, filterOptions, filterRows, SLOT_NAMES, startBlocker, type CompareFilter, type Row, type SlotIndex } from '@/lib/compare'
import { readPlaygroundPrefill } from '@/lib/playgroundPrefill'
import { documentDisplayName, isActiveJob, stageLabel } from '@/lib/workbench'
import { compareService } from '@/services/compare'
import { documentsService } from '@/services/documents'
import { getJob } from '@/services/jobs'

const CRUMBS = [{ label: '比对' }]
const ACTIONS = <Link to="/jobs?capability=compare" className={buttonClass({ variant: 'ghost' })}>比对记录</Link>
const snippets = compareCallSnippets()

const nameOf = async (documentId: string) => ({
  documentId,
  name: await documentsService.getStatus(documentId).then(documentDisplayName, () => '') || `文档 ${documentId.slice(0, 8)}`,
})

/** 比对页：左边原来的和新的两份原件，右边改动清单。 */
export function ComparePlayground() {
  usePageChrome('比对', CRUMBS, ACTIONS)
  const [searchParams, setSearchParams] = useSearchParams()
  const [linked] = useState(() => ({ job: searchParams.get('job') ?? '', documents: readPlaygroundPrefill(searchParams).documentIds.slice(0, 2) }))
  const [tab, setTab] = useState<WorkspaceTab>(linked.job ? 'results' : 'build')
  // 提交出去的任务和它比的是哪两份；左边换了文档，这份结果就不再对得上。
  const [run, setRun] = useState<{ jobId: string; documents: string } | null>(null)
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState('')
  const [restoreError, setRestoreError] = useState('')
  const [pane, setPane] = useState<Pane>('source')
  const [pickedFilter, setFilter] = useState<CompareFilter | null>(null)
  const [selectedKey, setSelectedKey] = useState('')
  const [side, setSide] = useState<SlotIndex>(0)
  const queryClient = useQueryClient()
  const work = useCompareSlots()
  const { slots, addDocuments } = work
  const pair = slots.map((slot) => slot?.documentId ?? '').join(',')

  // 手机上左右只显示一边：两份都齐了转到设置。
  const ready = slots.every((slot) => slot?.documentId)
  const [wasReady, setWasReady] = useState(false)
  if (wasReady !== ready) {
    setWasReady(ready)
    if (ready) setPane('content')
  }

  const restored = useRef(false)
  useEffect(() => {
    if (restored.current) return
    restored.current = true
    if (!linked.job) {
      // 个别打不开的跳过。
      void Promise.all(linked.documents.map(nameOf)).then((documents) => { if (documents.length) addDocuments(documents) })
      return
    }
    void getJob(linked.job).then(async (job) => {
      const spec = job.execution_spec as { capability?: string; documents?: { document_id: string }[] } | null | undefined
      if (spec?.capability !== 'compare') throw new Error('not-compare')
      const ids = spec.documents?.map((item) => item.document_id) ?? job.document_ids
      addDocuments(await Promise.all(ids.map(nameOf)))
      setRun({ jobId: job.job_id, documents: ids.join(',') })
    }).catch((error: unknown) => {
      setTab('build')
      setRestoreError(error instanceof Error && error.message === 'not-compare' ? '这个任务不是比对任务。' : describeApiError(error, '打不开这次比对，任务可能不存在或无权查看'))
    })
  }, [linked, addDocuments])

  const current = run && run.documents === pair ? run : null
  const jobQuery = useQuery({
    queryKey: ['compare-job', current?.jobId],
    queryFn: () => getJob(current!.jobId),
    enabled: !!current,
    refetchInterval: (query) => (query.state.status === 'error' ? 3000 : query.state.data && !isActiveJob(query.state.data) ? false : 1500),
  })
  const job = current ? jobQuery.data : undefined
  const active = !!current && (!job || isActiveJob(job))
  const resultQuery = useQuery({
    queryKey: ['compare-result', current?.jobId],
    queryFn: () => compareService.getResult(current!.jobId),
    enabled: job?.status === 'completed',
    retry: false,
    staleTime: Infinity,
  })
  const result = current ? resultQuery.data ?? undefined : undefined

  // 地址记着正在看的任务，刷新后打开它。
  const jobId = current?.jobId
  useEffect(() => {
    // 不先比一下会一直跳转
    if (jobId && searchParams.get('job') !== jobId) setSearchParams({ job: jobId }, { replace: true })
  }, [jobId, searchParams, setSearchParams])

  const all = useMemo(() => (result ? compareRows(result) : null), [result])
  const options = result ? filterOptions(result) : []
  const filter = options.find((option) => option.value === pickedFilter)?.value ?? options[0]?.value ?? 'all'
  const rows = useMemo(() => (all ? filterRows(all, filter) : []), [all, filter])
  // 结果一出来就选中第一处。
  const selected = rows.find((row) => row.key === selectedKey) ?? rows[0]
  const index = selected ? rows.indexOf(selected) : -1

  const select = (row: Row, clicked: boolean) => {
    setSelectedKey(row.key)
    // 只有一边有文字时，窄屏直接看那一边。
    if (row.type === 'added') setSide(1)
    else if (row.type === 'removed') setSide(0)
    if (clicked) setPane('source')
  }

  const missing = startBlocker(slots) || (active ? '正在比对，完成后可以再次提交' : '')

  const start = async () => {
    const [before, after] = slots
    if (!before?.documentId || !after?.documentId) return
    setRunError('')
    setRunning(true)
    try {
      const id = await compareService.submit(before.documentId, after.documentId)
      setRun({ jobId: id, documents: pair })
      setSelectedKey('')
      setFilter(null)
      setTab('results')
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    } catch (error) {
      setRunError(describeApiError(error, '提交比对失败，请稍后重试'))
    } finally {
      setRunning(false)
    }
  }

  const build = (
    <section className="space-y-4">
      {restoreError && <Notice tone="error">{restoreError}</Notice>}
      <DescriptionList items={SLOT_NAMES.map((term, at) => ({ term, value: slots[at]?.name ?? <span className="text-text-muted">还没选</span> }))} />
      <Button variant="secondary" disabled={!slots[0] && !slots[1]} onClick={work.swap}><ArrowUpDown className="h-4 w-4" />交换</Button>
      <p className="text-sm text-text-secondary">逐字比较两份文档。分段、换行不算改动，只差标点的地方单独列出。</p>
    </section>
  )

  const footer = (
    <>
      {runError && <Notice tone="error" className="w-full">{runError}</Notice>}
      <Button loading={running} disabled={!!missing} onClick={() => void start()}>开始比对</Button>
      <span className="text-sm text-text-secondary">{missing}</span>
    </>
  )

  const results = result ? (
    <CompareResultView
      key={current!.jobId}
      result={result}
      rows={rows}
      filter={filter}
      onFilter={(next) => { setFilter(next); setSelectedKey('') }}
      selected={selected}
      onSelect={select}
    />
  ) : !current ? (
    linked.job && !run && !restoreError ? <div className="p-5"><RowsSkeleton /></div>
      : <EmptyState title="还没有结果" body="选好原来的和新的两份，提交后改动会列在这里。" action={<Button variant="secondary" onClick={() => setTab('build')}>去设置</Button>} />
  ) : (
    <div className="min-h-0 flex-1 space-y-4 overflow-auto p-5">
      {jobQuery.isError && <Notice tone="warning">任务状态刷新失败，仍在重试。</Notice>}
      {job?.status === 'failed' && <Notice tone="error">{job.error || '比对失败，没有结果。'}</Notice>}
      {active && <Notice>{job?.stage === 'parsing' || job?.stage === 'llm' ? stageLabel(job.stage, 'compare') : '正在比对'}，完成后自动显示。</Notice>}
      {(active || resultQuery.isLoading) && <RowsSkeleton />}
      {resultQuery.isError && (
        <Notice tone="error" action={<Button variant="secondary" size="sm" onClick={() => void resultQuery.refetch()}>重试</Button>}>
          结果加载失败：{getApiErrorMessage(resultQuery.error, '请稍后重试')}
        </Notice>
      )}
      {resultQuery.isSuccess && !resultQuery.data && <Notice>任务已完成，但结果暂时读不到，请刷新重试。</Notice>}
    </div>
  )

  return (
    <Workspace
      id="compare"
      tab={tab}
      onTabChange={setTab}
      build={build}
      footer={footer}
      results={results}
      pane={pane}
      onPaneChange={setPane}
      sideClassName="md:w-[320px] lg:w-[360px] xl:w-[384px]"
      source={(
        <CompareDocuments
          work={work}
          result={result}
          row={selected}
          side={side}
          onSide={setSide}
          step={index < 0 ? null : { index, total: rows.length, go: (delta) => select(rows[index + delta], false) }}
        />
      )}
      code={<CodeTabs snippets={{ curl: snippets.curl, python: snippets.python, javascript: snippets.typescript }} />}
    />
  )
}
