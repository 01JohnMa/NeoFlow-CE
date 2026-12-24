import { ExtractResultView } from '@/components/extract/ExtractResultView'
import { useCallback, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { usePageChrome } from '@/components/layout/pageChrome'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useProfile } from '@/hooks/useProfile'
import { useWorkFiles } from '@/hooks/useWorkFiles'
import * as configurationsApi from '@/services/configurations'
import {
  extractService,
  type ExtractResultResponse,
  type SourceFocus,
} from '@/services/extract'
import { Button, buttonClass } from '@/components/ui/button'
import { confirm } from '@/components/ui/confirmStore'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { Field } from '@/components/ui/field'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { PageViewer } from '@/components/document/PageViewer'
import { FilesPane } from '@/components/playground/FilesPane'
import { Workspace, type WorkspaceTab } from '@/components/playground/Workspace'
import { fieldPath, orderedProperties } from '@/lib/extractSchema'
import { readPlaygroundPrefill } from '@/lib/playgroundPrefill'
import { resultMatchesJob } from '@/lib/extractSelection'
import { filesToSubmit } from '@/lib/workFiles'
import { cn } from '@/lib/utils'
import { describeApiError, getApiErrorMessage, getApiErrorStatus } from '@/lib/apiError'
import { extractCallSnippets } from '@/lib/callSnippets'
import { buildResult, labelForPath } from '@/lib/extractResult'
import { CodeTabs } from '@/components/playground/CodeTabs'

const LINK = 'text-primary-700 hover:underline'
const CRUMBS = [{ label: '抽取' }]
const ACTIONS = <Link to="/jobs?capability=extract" className={buttonClass({ variant: 'ghost' })}>抽取记录</Link>

class ResultJobMismatchError extends Error {
  constructor() {
    super('结果与所选任务不匹配')
  }
}

export function ExtractPlayground() {
  usePageChrome('抽取', CRUMBS, ACTIONS)
  const [activeTab, setActiveTab] = useState<WorkspaceTab>('build')
  const [searchParams] = useSearchParams()
  const [templateCode, setTemplateCode] = useState(() => readPlaygroundPrefill(searchParams).templateCode ?? '')
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState('')
  const [fieldsOpen, setFieldsOpen] = useState(false)
  const queryClient = useQueryClient()
  const { profile, isTenantAdmin } = useProfile()
  const [highlightPage, setHighlightPage] = useState(1)
  // 点了某个字段的来源：左侧改显示该页 + 来源框
  const [groundingFocus, setGroundingFocus] = useState<SourceFocus | null>(null)
  const openJob = useCallback(() => setActiveTab('results'), [])
  const work = useWorkFiles({ verb: '抽取', address: 'job', onJobOpened: openJob })
  const { files, selected } = work

  const configurationsQuery = useQuery({
    queryKey: ['extract-published-configurations', profile?.tenant_id],
    queryFn: () => configurationsApi.listMyPublishedExtractConfigurations(),
    enabled: !!profile?.tenant_id,
    staleTime: 30000,
  })
  const publishedConfigurations = configurationsQuery.data || []
  const selectedConfiguration = publishedConfigurations.find((configuration) => configuration.code === templateCode.trim())
  const selectedConfigurationCode = selectedConfiguration?.code
  const configurationDetailQuery = useQuery({
    queryKey: ['extract-published-configuration', profile?.tenant_id, selectedConfigurationCode],
    queryFn: () => configurationsApi.getMyExtractConfiguration(selectedConfigurationCode || ''),
    enabled: !!selectedConfigurationCode,
    staleTime: 30000,
  })
  const configurationDefinition = configurationDetailQuery.data
  const configurationFields = configurationDefinition?.data_schema
    ? orderedProperties(configurationDefinition.data_schema, configurationDefinition.ui || {})
    : []

  // 只按这份文件自己的任务读结果，绝不回退到文档最新结果。
  const resultJobId = selected?.status === 'done' ? selected.jobId : undefined
  const resultQuery = useQuery({
    queryKey: ['extract-result', resultJobId],
    queryFn: async (): Promise<ExtractResultResponse | null> => {
      try {
        const response = await extractService.getJobResult(resultJobId!)
        if (!resultMatchesJob(response, resultJobId)) {
          throw new ResultJobMismatchError()
        }
        return response
      } catch (error) {
        if (getApiErrorStatus(error) === 404) return null
        throw error
      }
    },
    enabled: !!resultJobId,
    retry: false,
    staleTime: 15000,
  })
  const displayableResult = resultJobId ? resultQuery.data ?? null : null

  const [viewerFile, setViewerFile] = useState(selected?.key)
  if (viewerFile !== selected?.key) {
    setViewerFile(selected?.key)
    setHighlightPage(1)
    setGroundingFocus(null)
  }

  // 来源定位里的表格对账：结果条目少于所引表格行数时提示可能漏抽（只读诊断）
  const groundingQuery = useQuery({
    queryKey: ['extract-grounding', displayableResult?.job_id],
    queryFn: () => extractService.getJobGrounding(displayableResult!.job_id),
    enabled: !!displayableResult?.job_id,
    staleTime: 60000,
    retry: false,
  })
  const shortLists = groundingQuery.data?.grounding.status === 'available'
    ? (groundingQuery.data.grounding.list_checks || []).filter((check) => check.status === 'fewer_items_than_table_rows')
    : []

  const showSource = (focus: SourceFocus) => {
    setHighlightPage(focus.page)
    setGroundingFocus(focus)
    // 手机上原文和结果只显示一个，点了来源就切过去。
    work.setPane('source')
  }

  const chosen = selectedConfiguration?.code
  const { targets, rerun } = filesToSubmit(files, chosen)
  const uploading = files.some((file) => file.status === 'uploading')
  const missing = !uploading && !files.some((file) => file.documentId) ? '先选文件'
    : uploading ? '等文件传完'
      : !chosen ? '先选一个模板'
        : !targets.length ? '正在抽取，完成后可以再次提交' : ''

  const handleRun = async () => {
    if (!chosen) return
    if (rerun && !(await confirm({
      title: '重新抽取',
      message: `${targets.length > 1 ? `这 ${targets.length} 份文档都` : '这份文档'}已经用这个模板抽取过，会重新抽取一遍。`,
      confirmText: '重新抽取',
    }))) return
    setRunError('')
    setRunning(true)
    try {
      const { submitted, failed } = await extractService.submitEach(chosen, targets.map((file) => file.documentId!))
      work.startJobs(submitted, chosen)
      work.failSubmits(failed.map((item) => ({ documentId: item.documentId, error: describeApiError(item.error, '提交抽取失败') })))
      if (failed.length) setRunError(`${failed.length} 份文档提交失败：${describeApiError(failed[0].error, '请稍后重试')}`)
      else setActiveTab('results')
      if (submitted.length) void queryClient.invalidateQueries({ queryKey: ['extract-history'] })
    } finally {
      setRunning(false)
    }
  }

  const snippets = extractCallSnippets({ templateCode })

  const build = (
    <section className="space-y-2">
      <Field
        label="抽取模板"
        error={configurationsQuery.isError ? '模板加载失败' : undefined}
        hint={configurationsQuery.isLoading ? '正在加载模板' : publishedConfigurations.length === 0 && !isTenantAdmin ? '还没有已发布的模板，请联系管理员' : undefined}
      >
        <Select
          className="max-w-md"
          placeholder="选择模板"
          disabled={publishedConfigurations.length === 0}
          value={selectedConfigurationCode ?? ''}
          onChange={setTemplateCode}
          options={publishedConfigurations.map((configuration) => ({ value: configuration.code, label: configuration.name }))}
        />
      </Field>
      {configurationsQuery.isError && <Button variant="link" onClick={() => void configurationsQuery.refetch()}>重新加载</Button>}
      {publishedConfigurations.length === 0 && configurationsQuery.isSuccess && isTenantAdmin && (
        <p className="text-sm text-text-secondary">
          还没有已发布的模板。<Link to="/configurations/new/ai" className={LINK}>用样例草拟一份</Link>，或<Link to="/configurations" className={LINK}>自己填字段</Link>。
        </p>
      )}
      {selectedConfigurationCode && configurationDetailQuery.isError && (
        <Notice tone="error" action={<Button variant="secondary" size="sm" onClick={() => void configurationDetailQuery.refetch()}>重试</Button>}>字段加载失败。</Notice>
      )}
      {selectedConfiguration && configurationDetailQuery.isSuccess && (
        <div className="text-sm">
          <p className={cn('text-text-secondary', !fieldsOpen && 'line-clamp-2')}>
            会取出 {configurationFields.length} 个字段：{configurationFields.map(([key]) => configurationDefinition?.ui?.[fieldPath('', key)]?.label || key).join('、')}
          </p>
          <p className="mt-1 flex gap-4">
            {configurationFields.length > 12 && <Button variant="link" aria-expanded={fieldsOpen} onClick={() => setFieldsOpen(!fieldsOpen)}>{fieldsOpen ? '收起' : '展开全部字段'}</Button>}
            {isTenantAdmin && <Link to={`/configurations/${selectedConfiguration.id}`} className={LINK}>修改模板</Link>}
          </p>
        </div>
      )}
    </section>
  )

  const footer = (
    <>
      {runError && <Notice tone="error" className="w-full">{runError}</Notice>}
      <Button loading={running} disabled={!!missing} onClick={() => void handleRun()}>
        {rerun ? (targets.length > 1 ? `重新抽取 ${targets.length} 份文档` : '重新抽取') : targets.length > 1 ? `抽取 ${targets.length} 份文档` : '开始抽取'}
      </Button>
      <span className="text-sm text-text-secondary">{missing || (targets.length > 1 ? '每份文档各出一份结果' : '')}</span>
    </>
  )

  const waiting = selected?.status === 'running'
  const resultsView = !selected || (!selected.jobId && selected.status !== 'failed') ? (
    <EmptyState title="还没有结果" body="选好模板和文档，提交后结果会显示在这里。" action={<Button variant="secondary" onClick={() => setActiveTab('build')}>去设置</Button>} />
  ) : (
    <>
      {templateCode && files.filter((file) => file.jobId).length > 1 && (
        <Link to={`/results?template=${encodeURIComponent(templateCode)}`} className={cn(LINK, 'self-end px-5 pt-3 text-sm')}>汇总成表</Link>
      )}
      <div className="min-h-0 flex-1 space-y-4 overflow-auto p-5">
        {work.pollFailed && <Notice tone="warning">任务状态刷新失败，仍在重试。</Notice>}
        {selected.status === 'failed' && <Notice tone="error">{selected.error || '抽取失败，没有结果。'}</Notice>}
        {resultQuery.isError && (
          <Notice tone="error">
            {resultQuery.error instanceof ResultJobMismatchError ? '结果读取有误，请刷新重试。' : `结果加载失败：${getApiErrorMessage(resultQuery.error, '请稍后重试')}`}
          </Notice>
        )}
        {waiting && <Notice>正在抽取，完成后自动显示。</Notice>}
        {(waiting || resultQuery.isLoading) && <RowsSkeleton />}
        {resultJobId && !resultQuery.isLoading && !resultQuery.isError && !displayableResult && <Notice>任务已完成，但结果暂时读不到，请刷新重试。</Notice>}
        {displayableResult && (
          <>
            {shortLists.map((check) => (
              <Notice key={check.path} tone="warning">
                “{labelForPath(buildResult(displayableResult.data, displayableResult.view), check.path) ?? '列表'}”返回 {check.returned_items} 项，原文表格有 {check.table_rows} 行，请核对是否有遗漏。
              </Notice>
            ))}
            <ExtractResultView
              key={displayableResult.job_id}
              data={displayableResult.data}
              view={displayableResult.view}
              engine={displayableResult.engine}
              fileName={selected.name}
              activePath={groundingFocus?.jobId === displayableResult.job_id ? groundingFocus.path : null}
              onLocate={(field, page) => showSource({ jobId: displayableResult.job_id, page, path: field.path })}
            />
          </>
        )}
      </div>
    </>
  )

  return (
    <Workspace
      id="extract"
      tab={activeTab}
      onTabChange={setActiveTab}
      build={build}
      footer={footer}
      results={resultsView}
      pane={work.pane}
      onPaneChange={work.setPane}
      source={(
        <FilesPane work={work} verb="抽取">
          {selected?.documentId && (
            <PageViewer key={selected.documentId} documentId={selected.documentId} fileName={selected.name} page={highlightPage} onPageChange={setHighlightPage} evidence={groundingFocus?.jobId === selected.jobId ? groundingFocus : null} />
          )}
        </FilesPane>
      )}
      code={<CodeTabs snippets={{ curl: snippets.curl, python: snippets.python, javascript: snippets.typescript }} />}
    />
  )
}
