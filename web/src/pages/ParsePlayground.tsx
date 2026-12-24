import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { usePageChrome } from '@/components/layout/pageChrome'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { documentsService } from '@/services/documents'
import { parseService, type ParseMode } from '@/services/parse'
import { Button, buttonClass } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { confirm } from '@/components/ui/confirmStore'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { Segmented } from '@/components/ui/tabs'
import { Workspace, type WorkspaceTab } from '@/components/playground/Workspace'
import { FilesPane } from '@/components/playground/FilesPane'
import { PageContent } from '@/components/parse-playground/PageContent'
import { PageViewer } from '@/components/document/PageViewer'
import { getParseResult } from '@/services/jobs'
import { pagePlainText, resultFullText } from '@/lib/parseContent'
import { parseCallSnippets } from '@/lib/callSnippets'
import { useWorkFiles } from '@/hooks/useWorkFiles'
import { toast } from '@/components/ui/toastStore'
import { CodeTabs } from '@/components/playground/CodeTabs'
import { describeApiError, getApiErrorMessage, getApiErrorStatus } from '@/lib/apiError'
import type { ParsePage, ParseResult, ProcessingJob } from '@/types'
import { Check, ChevronDown, Copy, Download, Maximize2 } from 'lucide-react'

const CRUMBS = [{ label: '解析' }]
const ACTIONS = <Link to="/jobs?capability=parse" className={buttonClass({ variant: 'ghost' })}>解析记录</Link>
const MODES = [{ value: 'pipeline', label: '快速' }, { value: 'vlm', label: '高精度' }] as const
const MODE_STORAGE_KEY = 'nf.parse.mode'

const DEFAULT_LANGUAGE = 'ch'
const LANGUAGE_OPTIONS = [
  { value: 'ch', label: '中文 / 英文（默认）' },
  { value: 'ch_server', label: '中文（含繁体、手写体）' },
  { value: 'en', label: '英文' },
  { value: 'chinese_cht', label: '繁体中文为主' },
  { value: 'japan', label: '日文为主' },
  { value: 'korean', label: '韩文' },
  { value: 'latin', label: '拉丁语系' },
  { value: 'arabic', label: '阿拉伯语系' },
  { value: 'cyrillic', label: '西里尔语系' },
  { value: 'east_slavic', label: '东斯拉夫语系' },
  { value: 'devanagari', label: '天城文语系' },
  { value: 'el', label: '希腊文' },
  { value: 'th', label: '泰文' },
  { value: 'ta', label: '泰米尔文' },
  { value: 'te', label: '泰卢固文' },
  { value: 'ka', label: '卡纳达文' },
] as const

function parseWatermarkKeywords(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter(Boolean)
}

export function ParsePlayground() {
  usePageChrome('解析', CRUMBS, ACTIONS)
  const [mode, setMode] = useState<ParseMode>(() => {
    const stored = window.localStorage.getItem(MODE_STORAGE_KEY)
    return stored === 'vlm' ? 'vlm' : 'pipeline'
  })
  const [targetPages, setTargetPages] = useState('')
  const [language, setLanguage] = useState<(typeof LANGUAGE_OPTIONS)[number]['value']>(DEFAULT_LANGUAGE)
  const [enableFormula, setEnableFormula] = useState(true)
  const [enableTable, setEnableTable] = useState(true)
  const [removeWatermark, setRemoveWatermark] = useState(false)
  const [watermarkKeywords, setWatermarkKeywords] = useState('')
  const [activeTab, setActiveTab] = useState<WorkspaceTab>('build')
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState('')
  // null = 还没翻页，跟着结果的第一页走。
  const [page, setPage] = useState<number | null>(null)
  const [selectedBlockId, setSelectedBlockId] = useState<string | null>(null)
  const previewRef = useRef<HTMLDivElement>(null)
  const [copied, setCopied] = useState(false)
  const queryClient = useQueryClient()

  useEffect(() => {
    window.localStorage.setItem(MODE_STORAGE_KEY, mode)
  }, [mode])

  const openJob = useCallback((job: ProcessingJob) => {
    const specMode = job.execution_spec?.effective_params?.model_version
    if (specMode === 'pipeline' || specMode === 'vlm') setMode(specMode)
    setActiveTab('results')
  }, [])
  const work = useWorkFiles({ verb: '解析', address: 'doc', onJobOpened: openJob })
  const { files, selected } = work
  const selectedDocumentId = selected?.documentId

  // 有本次任务就读任务自己的结果（从历史打开时看到的是那一次），否则读文档的最新结果。
  const resultJobId = selected?.status === 'done' ? selected.jobId : undefined
  const resultQuery = useQuery({
    queryKey: ['parse-result', selectedDocumentId, resultJobId ?? 'latest'],
    queryFn: async (): Promise<ParseResult | null> => {
      try {
        return resultJobId
          ? await getParseResult(resultJobId)
          : (await parseService.getDocumentParseResult(selectedDocumentId!)).data
      } catch (error) {
        const status = getApiErrorStatus(error)
        if (status === 404) return null
        throw error
      }
    },
    enabled: !!selectedDocumentId,
    retry: false,
    staleTime: 15000,
  })

  const result = resultQuery.data || null
  const pageCount = result?.pages.length ? Math.max(...result.pages.map((item) => item.page_no)) : null
  const shownPage = page ?? result?.pages[0]?.page_no ?? 1
  const currentPage: ParsePage | null = result?.pages.find((item) => item.page_no === shownPage) ?? null

  const [pageOwner, setPageOwner] = useState(selectedDocumentId)
  if (pageOwner !== selectedDocumentId) {
    setPageOwner(selectedDocumentId)
    setPage(null)
    setSelectedBlockId(null)
  }

  const run = async () => {
    if (ready.length === 0) return
    const parsed = ready.filter((file) => file.status === 'done' || file.status === 'failed').length
    if (parsed > 0 && !(await confirm({
      title: '重新解析',
      message: `${ready.length} 份文档里有 ${parsed} 份已经解析过，会按现在的设置重新解析。`,
      confirmText: '重新解析',
    }))) return

    setRunError('')
    setRunning(true)
    try {
      const documentIds = ready.map((file) => file.documentId!).sort()
      const keywords = parseWatermarkKeywords(watermarkKeywords)
      const response = await parseService.createJobs({
        document_ids: documentIds,
        parse_mode: mode,
        language,
        enable_formula: enableFormula,
        enable_table: enableTable,
        remove_watermark: removeWatermark,
        watermark_keywords: removeWatermark && keywords.length ? keywords : undefined,
        page_ranges: targetPages.trim() ? { target_pages: targetPages.trim() } : undefined,
      })
      work.startJobs(documentIds.map((documentId, index) => ({ documentId, jobId: response.job_ids[index] })))
      setActiveTab('results')
      void queryClient.invalidateQueries({ queryKey: ['parse-history'] })
    } catch (error) {
      setRunError(describeApiError(error, '提交解析失败'))
    } finally {
      setRunning(false)
    }
  }

  const handleCopyPage = async () => {
    if (!currentPage) return
    await navigator.clipboard.writeText(pagePlainText(currentPage))
    setCopied(true)
    window.setTimeout(() => setCopied(false), 1500)
  }

  const handleDownloadMarkdown = () => {
    if (!result) return
    const blob = new Blob([resultFullText(result)], { type: 'text/markdown;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `${selected?.name || 'parse-result'}.md`
    link.click()
    URL.revokeObjectURL(url)
  }

  const count = (status: string) => files.filter((file) => file.status === status).length
  const runningCount = count('running')
  const anyRunning = runningCount > 0
  const announcement = anyRunning
    ? `解析进行中：${runningCount} 个文件`
    : files.length > 0 && count('done') + count('failed') === files.length
      ? `解析结束：成功 ${count('done')}，失败 ${count('failed')}`
      : ''

  const ready = files.filter((file) => file.documentId)
  const uploading = count('uploading') > 0
  const snippets = parseCallSnippets({ parseMode: mode, language, enableFormula, enableTable, removeWatermark, watermarkKeywords, targetPages })

  const build = (
    <section className="space-y-5">
      <div className="space-y-1.5">
        <p className="text-sm font-medium">解析方式</p>
        <Segmented label="解析方式" options={MODES} value={mode} onChange={setMode} />
        <p className="text-xs text-text-muted">{mode === 'vlm' ? '适合扫描件和复杂版式，慢一些。' : '适合能选中文字的 PDF 和 Office 文件。'}</p>
      </div>
      <Field label="页码范围" hint="留空就解析全部，对这次所有文件生效">
        <Input className="max-w-xs" placeholder="例如 1,3,5-10" value={targetPages} onChange={(event) => setTargetPages(event.target.value)} />
      </Field>
      <details className="group">
        <summary className="flex w-fit cursor-pointer list-none items-center gap-1 text-sm font-medium text-primary-700">
          更多设置<ChevronDown className="h-4 w-4 group-open:rotate-180" aria-hidden="true" />
        </summary>
        <div className="mt-4 space-y-4">
          <Field label="文档语言"><Select className="max-w-xs" options={LANGUAGE_OPTIONS} value={language} onChange={setLanguage} /></Field>
          <div className="flex flex-wrap gap-x-6">
            <Checkbox label="识别公式" checked={enableFormula} onChange={(event) => setEnableFormula(event.target.checked)} />
            <Checkbox label="识别表格" checked={enableTable} onChange={(event) => setEnableTable(event.target.checked)} />
            <Checkbox label="去除水印" checked={removeWatermark} onChange={(event) => setRemoveWatermark(event.target.checked)} />
          </div>
          {removeWatermark && (
            <Field label="水印文字" hint="用逗号隔开；留空就把重复出现 3 次以上的文字当作水印">
              <Input value={watermarkKeywords} onChange={(event) => setWatermarkKeywords(event.target.value)} />
            </Field>
          )}
          <Button variant="link" onClick={() => { setMode('pipeline'); setLanguage(DEFAULT_LANGUAGE); setTargetPages(''); setEnableFormula(true); setEnableTable(true); setRemoveWatermark(false); setWatermarkKeywords('') }}>恢复默认设置</Button>
        </div>
      </details>
    </section>
  )

  const footer = (
    <>
      {runError && <Notice tone="error" className="w-full">{runError}</Notice>}
      <Button
        loading={running}
        disabled={anyRunning || uploading || !ready.length}
        onClick={() => void run()}
      >
        {ready.length > 1 ? `解析 ${ready.length} 份文档` : '开始解析'}
      </Button>
      <span className="text-sm text-text-secondary">{anyRunning ? '正在解析，完成后可以再次提交' : uploading ? '等文件传完' : ready.length ? '' : '先选文件'}</span>
    </>
  )

  const resultsView = !selected ? (
    <EmptyState title="还没有结果" body="选好文件并提交后，解析出的文字和表格会显示在这里。" action={<Button variant="secondary" onClick={() => setActiveTab('build')}>去设置</Button>} />
  ) : (
    <>
      <div className="flex items-center gap-1 px-5 pt-3">
        <span className="text-sm text-text-secondary">{result ? `第 ${shownPage} 页，已解析 ${result.pages.length} 页` : ''}</span>
        <Button variant="ghost" size="sm" className="ml-auto" disabled={!currentPage} onClick={() => void handleCopyPage()}>
          {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}复制本页
        </Button>
        <Button variant="ghost" size="sm" disabled={!result} onClick={handleDownloadMarkdown}><Download className="h-4 w-4" />下载全文</Button>
      </div>
      <div className="min-h-0 flex-1 space-y-4 overflow-auto p-5">
        {selected.error && <Notice tone="error">{selected.error}</Notice>}
        {resultQuery.isError && <Notice tone="error">结果加载失败：{getApiErrorMessage(resultQuery.error, '请稍后重试')}</Notice>}
        {selected.status === 'running' && <Notice>正在解析，完成后自动显示。</Notice>}
        {(resultQuery.isLoading || (selected.status === 'running' && !result)) && <RowsSkeleton />}
        {selected.status === 'ready' && !result && !resultQuery.isLoading && !resultQuery.isError && <EmptyState title="还没有解析" body="在设置里点“开始解析”。" />}
        {selected.status === 'done' && !result && !resultQuery.isLoading && <Notice>已解析完，正在读取结果。</Notice>}
        {currentPage && <PageContent page={currentPage} selectedBlockId={selectedBlockId} onSelectBlock={setSelectedBlockId} />}
        {result && !currentPage && <p className="py-8 text-center text-sm text-text-secondary">这一页没有解析内容。</p>}
      </div>
    </>
  )

  return (
    <>
      <Workspace
        id="parse"
        tab={activeTab}
        onTabChange={setActiveTab}
        build={build}
        footer={footer}
        results={resultsView}
        pane={work.pane}
        onPaneChange={work.setPane}
        source={(
          <FilesPane work={work} verb="解析">
            {selected?.documentId && (
              <div ref={previewRef} className="h-full min-h-0">
                <PageViewer
                  key={selected.documentId}
                  documentId={selected.documentId}
                  fileName={selected.name}
                  page={shownPage}
                  pageCount={pageCount}
                  onPageChange={(next) => { setPage(next); setSelectedBlockId(null) }}
                  parsePage={currentPage}
                  selectedBlockId={selectedBlockId}
                  onSelectBlock={setSelectedBlockId}
                  actions={(
                    <>
                      <Button variant="ghost" size="icon-sm" aria-label="下载原件" onClick={() => void documentsService.download(selected.documentId!, selected.name).catch(() => toast('下载失败，请重试'))}><Download className="h-4 w-4" /></Button>
                      <Button variant="ghost" size="icon-sm" aria-label="全屏" onClick={() => void previewRef.current?.requestFullscreen?.()}><Maximize2 className="h-4 w-4" /></Button>
                    </>
                  )}
                />
              </div>
            )}
          </FilesPane>
        )}
        code={<CodeTabs snippets={{ curl: snippets.curl, python: snippets.python, javascript: snippets.typescript }} />}
      />
      <p className="sr-only" aria-live="polite">{announcement}</p>
    </>
  )
}
