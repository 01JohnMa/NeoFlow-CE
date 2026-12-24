import { useCallback, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { Download } from 'lucide-react'
import { PageViewer } from '@/components/document/PageViewer'
import { usePageChrome } from '@/components/layout/pageChrome'
import { CategoryEditor } from '@/components/playground/CategoryEditor'
import { CodeTabs } from '@/components/playground/CodeTabs'
import { FilesPane } from '@/components/playground/FilesPane'
import { Workspace, type WorkspaceTab } from '@/components/playground/Workspace'
import { ClassifyResultView } from '@/components/sorting/ClassifyResultView'
import { SplitResultView } from '@/components/sorting/SplitResultView'
import { Button, buttonClass } from '@/components/ui/button'
import { confirm } from '@/components/ui/confirmStore'
import { Dialog } from '@/components/ui/dialog'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toastStore'
import { useProfile } from '@/hooks/useProfile'
import { useWorkFiles } from '@/hooks/useWorkFiles'
import { describeApiError, getApiErrorMessage } from '@/lib/apiError'
import { sortCallSnippets } from '@/lib/callSnippets'
import { generateTemplateCode } from '@/lib/configuration'
import { readPlaygroundPrefill } from '@/lib/playgroundPrefill'
import { downloadText, toCsv } from '@/lib/resultExport'
import {
  checkDraft,
  classifyTableRows,
  CONFIDENCE_LABELS,
  draftFromRules,
  emptyDraft,
  rulesFingerprint,
  SORT_LABELS,
  type ClassifyResult,
  type RulesDraft,
  type SortKind,
  type SortRules,
  type Uncategorized,
} from '@/lib/sorting'
import { filesToSubmit } from '@/lib/workFiles'
import * as configurationsApi from '@/services/configurations'
import { sortFormFields, sortingService, type SortSource } from '@/services/sorting'
import type { ProcessingJob } from '@/types'

const PAGES = {
  classify: {
    crumbs: [{ label: '分类' }],
    actions: <Link to="/jobs?capability=classify" className={buttonClass({ variant: 'ghost' })}>分类记录</Link>,
    instructionsHint: '类别之间容易混淆时，在这里写清怎么区分',
  },
  split: {
    crumbs: [{ label: '拆分' }],
    actions: <Link to="/jobs?capability=split" className={buttonClass({ variant: 'ghost' })}>拆分记录</Link>,
    instructionsHint: '怎么判断从哪一页切开，例如“附件跟着主文件，不单独切开”',
  },
}

const UNCATEGORIZED: { value: Uncategorized; label: string }[] = [
  { value: 'include', label: '单独列出' },
  { value: 'forbid', label: '归入最接近的类别' },
  { value: 'omit', label: '不列出，只写明页号' },
]

const EXAMPLE_RULES: SortRules = { categories: [{ name: '采购合同', description: null }, { name: '发票', description: null }], instructions: null }

/** 分类页和拆分页：规则写法相同，只有结果不一样。 */
export function SortPlayground({ kind }: { kind: SortKind }) {
  const verb = SORT_LABELS[kind]
  const page = PAGES[kind]
  usePageChrome(verb, page.crumbs, page.actions)
  const [searchParams] = useSearchParams()
  const [linkedTemplate] = useState(() => readPlaygroundPrefill(searchParams).templateCode ?? '')
  const [activeTab, setActiveTab] = useState<WorkspaceTab>('build')
  const [draft, setDraft] = useState<RulesDraft>(emptyDraft)
  const [templateCode, setTemplateCode] = useState(linkedTemplate)
  // 地址带来的模板，列表取到后填进编辑区一次。
  const [toApply, setToApply] = useState(linkedTemplate)
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState('')
  const [savingTemplate, setSavingTemplate] = useState(false)
  const [templateError, setTemplateError] = useState('')
  const [newName, setNewName] = useState<string | null>(null)
  const [shownPage, setShownPage] = useState(1)
  const queryClient = useQueryClient()
  const { profile, isTenantAdmin } = useProfile()

  const openJob = useCallback((job: ProcessingJob, markBasis: (basis: string) => void) => {
    setActiveTab('results')
    void (async () => {
      // 不走查询缓存：还在跑的任务这时没有结果，缓存下“没有”会盖住稍后出来的结果。
      const stored = await sortingService.getResult(job.job_id).catch(() => null)
      if (stored && stored.capability !== kind) return
      // 还没出结果的任务，规则从它的执行快照里读。
      const spec = job.execution_spec as { effective_params?: { rules?: SortRules }; template?: { code?: string } | null } | null | undefined
      const rules = stored?.rules ?? spec?.effective_params?.rules
      if (!rules) return
      setDraft(draftFromRules(rules))
      setTemplateCode((stored?.template ?? spec?.template)?.code ?? '')
      setToApply('')
      markBasis(rulesFingerprint(kind, rules))
    })().catch(() => undefined)
  }, [kind])
  const work = useWorkFiles({ verb: verb, address: 'job', onJobOpened: openJob })
  const { files, selected } = work

  const templatesQuery = useQuery({
    queryKey: ['sort-templates', profile?.tenant_id, kind],
    queryFn: () => sortingService.listTemplates(kind),
    enabled: !!profile?.tenant_id,
    staleTime: 30000,
  })
  const templates = templatesQuery.data ?? []
  const template = templates.find((item) => item.code === templateCode)
  if (toApply && templatesQuery.data) {
    const found = templatesQuery.data.find((item) => item.code === toApply)
    if (found) setDraft(draftFromRules(found.rules))
    setToApply('')
  }

  const checked = checkDraft(kind, draft)
  const { rules } = checked
  const basis = rules ? rulesFingerprint(kind, rules) : undefined
  const untouched = !!template && basis === rulesFingerprint(kind, template.rules)
  const source: SortSource | null = untouched ? { templateCode: template.code } : rules ? { rules } : null

  const { targets, rerun } = filesToSubmit(files, basis)
  const uploading = files.some((file) => file.status === 'uploading')
  const missing = !uploading && !files.some((file) => file.documentId) ? '先选文件'
    : uploading ? '等文件传完'
      : toApply && templatesQuery.isLoading ? '正在加载模板'
        : checked.empty ? '先写至少一个类别'
          : !rules ? '先改正标红的地方'
            : !targets.length ? `正在${verb}，完成后可以再次提交` : ''

  const handleRun = async () => {
    if (!source) return
    if (rerun && !(await confirm({
      title: `重新${verb}`,
      message: `${targets.length > 1 ? `这 ${targets.length} 份文档都` : '这份文档'}已经按这套类别${verb}过，会重新${verb}一遍。`,
      confirmText: `重新${verb}`,
    }))) return
    setRunError('')
    setRunning(true)
    try {
      const { submitted, failed } = await sortingService.submitEach(kind, targets.map((file) => file.documentId!), source)
      work.startJobs(submitted, basis)
      work.failSubmits(failed.map((item) => ({ documentId: item.documentId, error: describeApiError(item.error, `提交${verb}失败`) })))
      if (failed.length) setRunError(`${failed.length} 份文档提交失败：${describeApiError(failed[0].error, '请稍后重试')}`)
      else setActiveTab('results')
      if (submitted.length) void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    } finally {
      setRunning(false)
    }
  }

  const reloadTemplates = async () => {
    await queryClient.invalidateQueries({ queryKey: ['sort-templates'] })
    void queryClient.invalidateQueries({ queryKey: ['configurations'] })
  }

  const saveAsTemplate = async () => {
    const name = newName?.trim()
    if (!name || !rules || !profile?.tenant_id) return
    setTemplateError('')
    setSavingTemplate(true)
    try {
      const code = generateTemplateCode()
      const created = await configurationsApi.createConfiguration({ tenant_id: profile.tenant_id, name, code, type: kind, definition: { [kind]: rules } })
      await configurationsApi.publishConfiguration(created.id)
      await reloadTemplates()
      setTemplateCode(code)
      setNewName(null)
      toast('模板已保存')
    } catch (error) {
      setTemplateError(getApiErrorMessage(error, '保存模板失败，请稍后重试'))
    } finally {
      setSavingTemplate(false)
    }
  }

  const updateTemplate = async () => {
    if (!template || !rules) return
    if (!(await confirm({ title: '更新模板', message: `「${template.name}」会发布新的一版，之后用它提交的都按新规则。`, confirmText: '更新模板' }))) return
    setTemplateError('')
    setSavingTemplate(true)
    try {
      await configurationsApi.updateConfiguration(template.id, { definition: { [kind]: rules } })
      await configurationsApi.publishConfiguration(template.id)
      await reloadTemplates()
      toast('模板已更新')
    } catch (error) {
      setTemplateError(getApiErrorMessage(error, '更新模板失败，请稍后重试'))
    } finally {
      setSavingTemplate(false)
    }
  }

  // 只按每份文件自己的任务读结果。
  const doneFiles = files.filter((file) => file.status === 'done' && file.jobId)
  const resultQueries = useQueries({
    queries: doneFiles.map((file) => ({
      queryKey: ['sorting-result', file.jobId],
      queryFn: () => sortingService.getResult(file.jobId!),
      retry: false,
      staleTime: 15000,
    })),
  })
  const classified = doneFiles.flatMap((file, index) => {
    const data = resultQueries[index]?.data
    return data?.capability === 'classify' ? [{ key: file.key, name: file.name, result: data.result as ClassifyResult }] : []
  })
  const selectedIndex = doneFiles.findIndex((file) => file.key === selected?.key)
  const resultQuery = selectedIndex >= 0 ? resultQueries[selectedIndex] : undefined
  const stored = resultQuery?.data

  const [viewerFile, setViewerFile] = useState(selected?.key)
  if (viewerFile !== selected?.key) {
    setViewerFile(selected?.key)
    setShownPage(1)
  }

  const showPage = (next: number) => {
    setShownPage(next)
    // 手机上原文和结果只显示一个，点了页码就切过去。
    work.setPane('source')
  }

  const patch = (value: Partial<RulesDraft>) => setDraft((current) => ({ ...current, ...value }))

  const build = (
    <section className="space-y-5">
      <Field
        label="模板"
        error={templatesQuery.isError ? '模板加载失败' : undefined}
        hint={template && !untouched ? '已改动，按下面的规则提交' : undefined}
      >
        <Select
          className="max-w-md"
          value={template?.code ?? ''}
          onChange={(code) => {
            setTemplateCode(code)
            setToApply('')
            const next = templates.find((item) => item.code === code)
            if (next) setDraft(draftFromRules(next.rules))
          }}
          options={[{ value: '', label: '不用模板' }, ...templates.map((item) => ({ value: item.code, label: item.name }))]}
        />
      </Field>
      {templatesQuery.isError && <Button variant="link" onClick={() => void templatesQuery.refetch()}>重新加载</Button>}
      {linkedTemplate && templateCode === linkedTemplate && templatesQuery.isSuccess && !template && (
        <Notice tone="warning">这个模板还没发布或已经归档，这里只能用已发布的模板。</Notice>
      )}
      <CategoryEditor categories={draft.categories} errors={checked.rowErrors} onChange={(categories) => patch({ categories })} />
      <Field label="补充说明" hint={page.instructionsHint} error={checked.instructionsError}>
        <Textarea value={draft.instructions} onChange={(event) => patch({ instructions: event.target.value })} />
      </Field>
      {kind === 'classify' ? (
        <Field label="只看前几页" hint="留空就从头读到读不下为止" error={checked.maxPagesError}>
          <Input className="max-w-40" type="number" min={1} step={1} value={draft.maxPages} onChange={(event) => patch({ maxPages: event.target.value })} />
        </Field>
      ) : (
        <Field label="对不上任何类别的页">
          <Select className="max-w-xs" options={UNCATEGORIZED} value={draft.uncategorized} onChange={(uncategorized) => patch({ uncategorized })} />
        </Field>
      )}
      {isTenantAdmin && (
        <div className="flex flex-wrap gap-2">
          {template && !untouched && <Button variant="secondary" loading={savingTemplate && newName === null} disabled={!rules} onClick={() => void updateTemplate()}>更新模板</Button>}
          <Button variant="secondary" disabled={!rules || savingTemplate} onClick={() => { setTemplateError(''); setNewName('') }}>存为模板</Button>
        </div>
      )}
      {templateError && newName === null && <Notice tone="error">{templateError}</Notice>}
    </section>
  )

  const footer = (
    <>
      {runError && <Notice tone="error" className="w-full">{runError}</Notice>}
      <Button loading={running} disabled={!!missing} onClick={() => void handleRun()}>
        {rerun ? (targets.length > 1 ? `重新${verb} ${targets.length} 份文档` : `重新${verb}`) : targets.length > 1 ? `${verb} ${targets.length} 份文档` : `开始${verb}`}
      </Button>
      <span className="text-sm text-text-secondary">{missing || (targets.length > 1 ? '每份文档各出一份结果' : '')}</span>
    </>
  )

  const waiting = selected?.status === 'running'
  const resultsView = !selected || (!selected.jobId && selected.status !== 'failed') ? (
    <EmptyState title="还没有结果" body="写好类别、选好文档，提交后结果会显示在这里。" action={<Button variant="secondary" onClick={() => setActiveTab('build')}>去设置</Button>} />
  ) : (
    <div className="min-h-0 flex-1 space-y-4 overflow-auto p-5">
      {kind === 'classify' && classified.length > 1 && (
        <div className="space-y-2">
          <div className="flex justify-end">
            <Button variant="ghost" size="sm" onClick={() => downloadText('分类结果.csv', toCsv(classifyTableRows(classified)), 'text/csv')}><Download className="h-4 w-4" />导出表格</Button>
          </div>
          <Table>
            <THead><TH>文件</TH><TH>类别</TH><TH>把握</TH></THead>
            <tbody>
              {classified.map((row) => (
                <TR key={row.key} selected={row.key === selected.key} className="cursor-pointer" onClick={() => work.select(row.key)}>
                  <TD main><Button variant="link" className="block max-w-full truncate text-text-primary" onClick={() => work.select(row.key)}>{row.name}</Button></TD>
                  <TD className="max-w-40 truncate">{row.result.category ?? '没有对得上的类别'}</TD>
                  <TD muted>{CONFIDENCE_LABELS[row.result.confidence]}</TD>
                </TR>
              ))}
            </tbody>
          </Table>
        </div>
      )}
      {work.pollFailed && <Notice tone="warning">任务状态刷新失败，仍在重试。</Notice>}
      {selected.status === 'failed' && <Notice tone="error">{selected.error || `${verb}失败，没有结果。`}</Notice>}
      {resultQuery?.isError && (
        <Notice tone="error" action={<Button variant="secondary" size="sm" onClick={() => void resultQuery.refetch()}>重试</Button>}>
          结果加载失败：{getApiErrorMessage(resultQuery.error, '请稍后重试')}
        </Notice>
      )}
      {waiting && <Notice>正在{verb}，完成后自动显示。</Notice>}
      {(waiting || resultQuery?.isLoading) && <RowsSkeleton />}
      {resultQuery && !resultQuery.isLoading && !resultQuery.isError && !stored && <Notice>任务已完成，但结果暂时读不到，请刷新重试。</Notice>}
      {stored && stored.capability !== kind && <Notice>这是一个{SORT_LABELS[stored.capability]}任务，请到<Link to={`/${stored.capability}?job=${stored.job_id}`} className="text-primary-700 hover:underline">{SORT_LABELS[stored.capability]}页</Link>查看。</Notice>}
      {stored?.capability === 'classify' && kind === 'classify' && <ClassifyResultView result={stored.result} onShowPage={showPage} />}
      {stored?.capability === 'split' && kind === 'split' && (
        <SplitResultView key={stored.job_id} jobId={stored.job_id} documentId={stored.document_id} result={stored.result} savable={stored.savable} currentPage={shownPage} onShowPage={showPage} />
      )}
    </div>
  )

  const snippets = sortCallSnippets(kind, sortFormFields(source ?? {
    rules: { ...EXAMPLE_RULES, ...(kind === 'split' ? { allow_uncategorized: draft.uncategorized } : {}) },
  }))

  return (
    <>
      <Workspace
        id={kind}
        tab={activeTab}
        onTabChange={setActiveTab}
        build={build}
        footer={footer}
        results={resultsView}
        pane={work.pane}
        onPaneChange={work.setPane}
        source={(
          <FilesPane work={work} verb={verb}>
            {selected?.documentId && (
              <PageViewer key={selected.documentId} documentId={selected.documentId} fileName={selected.name} page={shownPage} pageCount={stored?.result.page_count} onPageChange={setShownPage} />
            )}
          </FilesPane>
        )}
        code={<CodeTabs snippets={{ curl: snippets.curl, python: snippets.python, javascript: snippets.typescript }} />}
      />
      {newName !== null && (
        <Dialog
          title="存为模板"
          closeOn="button"
          onClose={() => setNewName(null)}
          footer={(
            <>
              <Button variant="secondary" onClick={() => setNewName(null)}>取消</Button>
              <Button type="submit" form="save-template" loading={savingTemplate} disabled={!newName.trim() || !rules}>保存模板</Button>
            </>
          )}
        >
          <form id="save-template" className="space-y-3" onSubmit={(event) => { event.preventDefault(); void saveAsTemplate() }}>
            <Field label="名称" required><Input value={newName} onChange={(event) => setNewName(event.target.value)} /></Field>
            {templateError && <Notice tone="error">{templateError}</Notice>}
          </form>
        </Dialog>
      )}
    </>
  )
}
