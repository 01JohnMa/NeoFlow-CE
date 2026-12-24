import { useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Copy, Download, MoreHorizontal, Pencil, RefreshCw } from 'lucide-react'
import { documentsService } from '@/services/documents'
import { parseService } from '@/services/parse'
import { extractService, type SourceFocus } from '@/services/extract'
import { listJobs } from '@/services/jobs'
import { usePageChrome, type Crumb } from '@/components/layout/pageChrome'
import { ApiAlert } from '@/components/console/feedback'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { PageViewer } from '@/components/document/PageViewer'
import { SplitView, type Pane } from '@/components/document/SplitView'
import { PageContent } from '@/components/parse-playground/PageContent'
import { ExtractResultView } from '@/components/extract/ExtractResultView'
import { RenameDialog } from '@/components/document/RenameDialog'
import { Button, buttonClass } from '@/components/ui/button'
import { Menu } from '@/components/ui/menu'
import { Notice } from '@/components/ui/notice'
import { Tabs } from '@/components/ui/tabs'
import { toast } from '@/components/ui/toastStore'
import { getApiErrorMessage, getApiErrorStatus } from '@/lib/apiError'
import { cn } from '@/lib/utils'
import { resultFullText } from '@/lib/parseContent'
import { getBlockTypeLabel } from '@/lib/parseViewer'
import { isActiveJob } from '@/lib/workbench'
import { shouldHideDownloadForType } from '@/config/features'

const TABS = [
  { value: 'content', label: '内容' },
  { value: 'extract', label: '抽取结果' },
  { value: 'blocks', label: '版面块' },
  { value: 'json', label: 'JSON' },
] as const

export function DocumentDetailPage() {
  const { id = '' } = useParams()
  const [tab, setTab] = useState<(typeof TABS)[number]['value']>('content')
  const [raw, setRaw] = useState(false)
  const [pane, setPane] = useState<Pane>('content')
  const [page, setPage] = useState<number | null>(null)
  const [blockId, setBlockId] = useState<string | null>(null)
  const [focus, setFocus] = useState<SourceFocus | null>(null)
  const [renaming, setRenaming] = useState(false)
  const queryClient = useQueryClient()

  const status = useQuery({
    queryKey: ['document-status', id],
    queryFn: () => documentsService.getStatus(id),
    enabled: !!id,
  })
  const jobs = useQuery({
    queryKey: ['document-jobs', id],
    queryFn: () => listJobs({ document_id: id, capability: 'parse', limit: 5 }),
    enabled: !!id,
    refetchInterval: (query) => (query.state.data?.some(isActiveJob) ? 2000 : false),
  })
  // 有新任务解析完成就换键重读，不用手动刷新。
  const parsedJobId = jobs.data?.find((job) => job.status === 'completed')?.job_id
  const parsed = useQuery({
    queryKey: ['document-parse', id, parsedJobId],
    queryFn: async () => {
      try { return await parseService.getDocumentParseResult(id) } catch (error) {
        if (getApiErrorStatus(error) === 404) return null
        throw error
      }
    },
    enabled: !!id && !jobs.isLoading,
    retry: false,
  })
  const extracted = useQuery({
    queryKey: ['document-extract', id],
    queryFn: async () => {
      try { return await extractService.getDocumentResult(id) } catch (error) {
        if (getApiErrorStatus(error) === 404) return null
        throw error
      }
    },
    // 多数文档没抽取过，打开「抽取」页签时才去取
    enabled: !!id && tab === 'extract',
    retry: false,
  })

  const fileName = status.data?.display_name || status.data?.original_file_name || '文档'
  const crumbs = useMemo<Crumb[]>(() => [{ label: '文档', to: '/documents' }, { label: fileName }], [fileName])

  const hideDownload = shouldHideDownloadForType(status.data?.document_type)

  // 顶栏按钮只跟文档走；放进 useMemo 里建，避免每次渲染都改顶栏造成循环。
  const actions = useMemo(() => (
    <>
      <Menu
        label="文档操作"
        trigger={<MoreHorizontal className="h-4 w-4" />}
        triggerProps={{ variant: 'secondary', size: 'icon' }}
        items={[
          { label: '重新解析', icon: <RefreshCw className="h-4 w-4" />, onSelect: () => {
            void parseService.createJobs({ document_ids: [id] })
              .then(() => { toast('已提交解析'); void queryClient.invalidateQueries({ queryKey: ['document-jobs', id] }) })
              .catch((error) => toast(getApiErrorMessage(error, '提交解析失败')))
          } },
          { label: '重命名', icon: <Pencil className="h-4 w-4" />, onSelect: () => setRenaming(true) },
          ...(hideDownload ? [] : [{ label: '下载原件', icon: <Download className="h-4 w-4" />, onSelect: () => void documentsService.download(id, fileName).catch(() => toast('下载失败，请重试')) }]),
        ]}
      />
      <Link to={`/extract?doc=${id}`} className={buttonClass()}>抽取</Link>
    </>
  ), [id, fileName, hideDownload, queryClient])
  usePageChrome(fileName, crumbs, actions)

  if (status.isLoading) return <div className="px-4 md:px-8"><RowsSkeleton /></div>
  if (status.isError) return <div className="px-4 md:px-8"><ApiAlert error={status.error} fallback="文档不存在或无权查看" onRetry={() => void status.refetch()} /></div>

  const result = parsed.data?.data
  const shownPage = page ?? result?.pages[0]?.page_no ?? 1
  const current = result?.pages.find((item) => item.page_no === shownPage) ?? null
  const pageCount = result?.pages.length ? Math.max(...result.pages.map((item) => item.page_no)) : null
  const activeJob = jobs.data?.find(isActiveJob)

  const goToPage = (next: number) => {
    setPage(next)
    setBlockId(null)
    setFocus(null)
  }

  const copy = async () => {
    if (!result) return
    await navigator.clipboard.writeText(resultFullText(result))
    toast('全文已复制')
  }

  const source = (
    <PageViewer
      key={id}
      documentId={id}
      fileName={fileName}
      page={shownPage}
      pageCount={pageCount}
      evidence={tab === 'extract' ? focus : null}
      onPageChange={goToPage}
      parsePage={current}
      selectedBlockId={blockId}
      onSelectBlock={(next) => { setBlockId(next); if (tab !== 'blocks') { setTab('content'); setRaw(false) } }}
    />
  )

  return (
    <SplitView pane={pane} onPaneChange={setPane} source={source}>
      <Tabs label="文档内容" className="shrink-0 px-5" options={TABS} value={tab} onChange={setTab} />
      <div role="tabpanel" className="min-h-0 flex-1 overflow-auto p-5 text-sm">
        {activeJob && <Notice className="mb-4">正在解析，完成后自动显示。</Notice>}
        {!activeJob && !result && status.data?.status === 'failed' && <Notice tone="error" className="mb-4">{status.data.error_message || '解析失败，可以重新解析。'}</Notice>}
        {parsed.isError && <ApiAlert error={parsed.error} fallback="解析结果加载失败" onRetry={() => void parsed.refetch()} />}
        {parsed.isLoading && tab !== 'extract' && <RowsSkeleton />}
        {!result && !parsed.isLoading && !parsed.isError && !activeJob && tab !== 'extract' && (
          <EmptyState title="还没有解析" body="解析后可以在这里查看文字、表格和版面。直接抽取也会自动解析。" action={(
            <Button variant="secondary" onClick={() => {
              void parseService.createJobs({ document_ids: [id] })
                .then(() => void jobs.refetch())
                .catch((error) => toast(getApiErrorMessage(error, '提交解析失败')))
            }}>解析</Button>
          )} />
        )}
        {tab === 'content' && result && (
          <>
            <div className="mb-3 flex items-center gap-2">
              <span className="text-text-secondary">{raw ? '全文 Markdown' : `第 ${shownPage} 页`}</span>
              <Button size="sm" variant="secondary" className="ml-auto" aria-pressed={raw} onClick={() => setRaw((value) => !value)}>{raw ? '看排版' : '看 Markdown'}</Button>
              <Button size="sm" variant="secondary" onClick={() => void copy()}><Copy className="h-3.5 w-3.5" />复制全文</Button>
            </div>
            {raw
              ? <pre className="whitespace-pre-wrap break-words font-mono text-xs">{resultFullText(result)}</pre>
              : current ? <PageContent page={current} selectedBlockId={blockId} onSelectBlock={(next) => { setBlockId(next); setFocus(null) }} />
                : <p className="text-text-muted">这一页没有解析内容。</p>}
          </>
        )}
        {tab === 'json' && result && <pre className="whitespace-pre-wrap break-all font-mono text-xs">{JSON.stringify(result, null, 2)}</pre>}
        {tab === 'blocks' && current && (
          <ul className="divide-y divide-border-default">
            {[...current.blocks].sort((a, b) => a.reading_order - b.reading_order).map((block) => (
              <li key={block.id}>
                <Button variant="ghost" aria-pressed={blockId === block.id} className={cn('h-auto w-full justify-start gap-4 py-2 text-left font-normal text-text-primary', blockId === block.id && 'bg-primary-50')} onClick={() => { setBlockId(block.id); setFocus(null) }}>
                  <span className="w-20 shrink-0 text-text-muted">{getBlockTypeLabel(block.type)}</span>
                  <span className="min-w-0 truncate">{block.text || block.latex || '没有文字'}</span>
                </Button>
              </li>
            ))}
          </ul>
        )}
        {tab === 'extract' && (
          extracted.isLoading ? <RowsSkeleton />
            : extracted.isError ? <ApiAlert error={extracted.error} fallback="抽取结果加载失败" onRetry={() => void extracted.refetch()} />
              : extracted.data ? (
                <ExtractResultView
                  data={extracted.data.data}
                  view={extracted.data.view}
                  engine={extracted.data.engine}
                  fileName={fileName}
                  activePath={focus?.path}
                  onLocate={(field, target) => {
                    setPage(target)
                    setFocus({ jobId: extracted.data!.job_id, page: target, path: field.path })
                    setPane('source')
                  }}
                />
              ) : <EmptyState title="还没有抽取结果" body="选一个模板抽取后，结果会显示在这里。" action={<Link to={`/extract?doc=${id}`} className={buttonClass({ variant: 'secondary' })}>去抽取</Link>} />
        )}
      </div>
      {renaming && <RenameDialog documentId={id} name={fileName} onClose={() => setRenaming(false)} onRenamed={() => void status.refetch()} />}
    </SplitView>
  )
}
