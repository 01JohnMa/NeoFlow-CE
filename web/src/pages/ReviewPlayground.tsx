import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { PageViewer } from '@/components/document/PageViewer'
import { usePageChrome } from '@/components/layout/pageChrome'
import { CheckEditor } from '@/components/playground/CheckEditor'
import { CodeTabs } from '@/components/playground/CodeTabs'
import { FilesPane } from '@/components/playground/FilesPane'
import { Workspace, type WorkspaceTab } from '@/components/playground/Workspace'
import { AnnotatedExport } from '@/components/review/AnnotatedExport'
import { DraftChecksDialog } from '@/components/review/DraftChecksDialog'
import { ReviewResultView } from '@/components/review/ReviewResultView'
import { ReviewRunTable } from '@/components/review/ReviewRunTable'
import { Button, buttonClass } from '@/components/ui/button'
import { confirm } from '@/components/ui/confirmStore'
import { Dialog } from '@/components/ui/dialog'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { Segmented } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toastStore'
import { useProfile } from '@/hooks/useProfile'
import { useReviewJobs, type ReviewEntry } from '@/hooks/useReviewJobs'
import { useWorkFiles } from '@/hooks/useWorkFiles'
import { describeApiError, getApiErrorMessage } from '@/lib/apiError'
import { reviewCallSnippets } from '@/lib/callSnippets'
import { generateTemplateCode } from '@/lib/configuration'
import { readPlaygroundPrefill } from '@/lib/playgroundPrefill'
import { downloadText, toCsv } from '@/lib/resultExport'
import {
  appendChecks, checkReviewDraft, draftFromReviewRules, emptyReviewDraft, labelError, LABEL_MAX, MAX_DOCUMENTS, missingLabels,
  ownChecks, restoredLabels, reviewDocuments, reviewFingerprint, reviewMode, reviewTableRowsByFile, separateTargets, shortNames, suggestLabels, unsavedDraft,
  type Check, type Evidence, type ReviewDraft, type ReviewMode, type ReviewRules,
} from '@/lib/review'
import { documentDisplayName, stageLabel } from '@/lib/workbench'
import * as configurationsApi from '@/services/configurations'
import { documentsService } from '@/services/documents'
import { getJob } from '@/services/jobs'
import { reviewFormFields, reviewService, type ReviewSource, type ReviewStarter } from '@/services/review'
import type { ProcessingJob } from '@/types'

// 下拉里现成清单和自己的模板放在一起，值加前缀区分。
const STARTER = 'starter:'
const CRUMBS = [{ label: '审核' }]
const ACTIONS = <Link to="/jobs?capability=review" className={buttonClass({ variant: 'ghost' })}>审核记录</Link>
const EXAMPLE_RULES: ReviewRules = { checks: [{ name: '甲乙双方名称一致', requirement: null, severity: 'high' }, { name: '写明违约责任', requirement: null, severity: 'medium' }], instructions: null }

const MODES: { value: ReviewMode; label: string }[] = [
  { value: 'together', label: '一起核对' },
  { value: 'separately', label: '每份单独审' },
]

/** 提交时的内容，用来认出“这几份已经按这套审核点审过”。 */
const submissionBasis = (rules: ReviewRules, documents: ReturnType<typeof reviewDocuments>) =>
  JSON.stringify([reviewFingerprint(rules), documents.map((item) => [item.documentId, item.label])])

/** 审核页：左边几份文档一起核对算一个任务，每份单独审则一份一个任务。 */
export function ReviewPlayground() {
  usePageChrome('审核', CRUMBS, ACTIONS)
  const [searchParams, setSearchParams] = useSearchParams()
  const [linkedJob] = useState(() => searchParams.get('job') ?? '')
  const [linkedTemplate] = useState(() => readPlaygroundPrefill(searchParams).templateCode ?? '')
  const [activeTab, setActiveTab] = useState<WorkspaceTab>(linkedJob ? 'results' : 'build')
  const [draft, setDraft] = useState<ReviewDraft>(emptyReviewDraft)
  const [labels, setLabels] = useState<Record<string, string>>({})
  const [templateCode, setTemplateCode] = useState(linkedTemplate)
  // 地址带来的模板，列表取到后填进编辑区一次。
  const [toApply, setToApply] = useState(linkedTemplate)
  // 这一轮提交出去的任务。
  const [run, setRun] = useState<ReviewEntry[]>([])
  const [pickedMode, setPickedMode] = useState<ReviewMode | null>(null)
  const [drafting, setDrafting] = useState(false)
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState('')
  const [restoreError, setRestoreError] = useState('')
  const [savingTemplate, setSavingTemplate] = useState(false)
  const [templateError, setTemplateError] = useState('')
  const [newName, setNewName] = useState<string | null>(null)
  // 左边正在看哪份的哪一页；marks 是点引文带来的框，只标在那一页。
  const [view, setView] = useState<{ documentId: string; page: number; markPage?: number; marks?: number[][] }>({ documentId: '', page: 1 })
  const queryClient = useQueryClient()
  const { profile, isTenantAdmin } = useProfile()

  const work = useWorkFiles({ verb: '审核', address: 'none' })
  const { files, selected, addDocuments } = work
  const shownLabels = suggestLabels(files, draft.documentLabels, labels)
  const documents = reviewDocuments(files.flatMap((file) => file.documentId ?? []), shownLabels)
  const nameOfFile = (documentId: string) => files.find((file) => file.documentId === documentId)?.name

  // 按地址里的任务恢复文档、身份和审核点；结果另外读。
  const open = useCallback(async (opened: ProcessingJob) => {
    const spec = opened.execution_spec as {
      capability?: string
      effective_params?: { rules?: ReviewRules }
      documents?: { document_id: string; label: string | null }[]
      template?: { code?: string } | null
    } | null | undefined
    if (spec?.capability !== 'review' || !spec.effective_params?.rules) throw new Error('not-review')
    const rules = spec.effective_params.rules
    const listed = spec.documents ?? opened.document_ids.map((id) => ({ document_id: id, label: null }))
    const named = await Promise.all(listed.map(async ({ document_id }) => ({
      documentId: document_id,
      name: await documentsService.getStatus(document_id).then(documentDisplayName, () => '') || `文档 ${document_id.slice(0, 8)}`,
    })))
    addDocuments(named)
    setLabels(restoredLabels(listed))
    setDraft(draftFromReviewRules(rules))
    setTemplateCode(spec.template?.code ?? '')
    setToApply('')
    if (listed.length > 1) setPickedMode('together')
    setRun([{
      documents: named,
      jobId: opened.job_id,
      basis: submissionBasis({ ...rules, document_labels: rules.document_labels ?? [] }, listed.map((item) => ({ documentId: item.document_id, label: item.label }))),
    }])
  }, [addDocuments])

  const restored = useRef(false)
  useEffect(() => {
    if (restored.current || !linkedJob) return
    restored.current = true
    getJob(linkedJob).then(open).catch((error: unknown) => {
      setActiveTab('build')
      setRestoreError(error instanceof Error && error.message === 'not-review' ? '这个任务不是审核任务。' : describeApiError(error, '打不开这次审核，任务可能不存在或无权查看'))
    })
  }, [linkedJob, open])

  const templatesQuery = useQuery({
    queryKey: ['review-templates', profile?.tenant_id],
    queryFn: () => reviewService.listTemplates(),
    enabled: !!profile?.tenant_id,
    staleTime: 30000,
  })
  const templates = templatesQuery.data ?? []
  const template = templates.find((item) => item.code === templateCode)
  if (toApply && templatesQuery.data) {
    const found = templatesQuery.data.find((item) => item.code === toApply)
    if (found) setDraft(draftFromReviewRules(found.rules))
    setToApply('')
  }

  const checked = checkReviewDraft(draft)
  const { rules } = checked
  const untouched = !!template && !!rules && reviewFingerprint(rules) === reviewFingerprint({ ...template.rules, document_labels: template.rules.document_labels ?? [] })
  const source: ReviewSource | null = untouched ? { templateCode: template.code } : rules ? { rules } : null

  const uploading = files.some((file) => file.status === 'uploading')
  const separate = documents.length > 1 && reviewMode(pickedMode, draft.documentLabels) === 'separately'
  const identityError = separate ? undefined : labelError(documents)

  const rows = useReviewJobs(run)
  const selectedId = selected?.documentId
  const shown = rows.find((row) => row.entry.documents.some((item) => item.documentId === selectedId)) ?? (rows.length === 1 ? rows[0] : undefined)
  const stored = shown?.result.data
  const documentNames = shortNames(stored?.documents ?? [])

  // 地址记着正在看的那个任务，刷新后打开它。
  const shownJobId = shown?.entry.jobId
  useEffect(() => {
    // 不先比一下会一直跳转
    if (shownJobId && searchParams.get('job') !== shownJobId) setSearchParams({ job: shownJobId }, { replace: true })
  }, [shownJobId, searchParams, setSearchParams])

  // 分开审时每份自己算指纹，不带身份。
  const alone = (documentId: string) => ({ documentId, label: null })
  const previous = (documentId: string) => rows.find(({ entry }) => entry.documents.length === 1 && entry.documents[0].documentId === documentId)
  const plan = separate
    ? separateTargets(documents.map((item) => alone(item.documentId)), (item) => {
      const row = previous(item.documentId)
      return rules && row?.entry.basis === submissionBasis(rules, [item]) ? row.state : undefined
    })
    : {
      targets: documents,
      rerun: !!rules && rows.length === 1 && rows[0].state === 'done' && rows[0].entry.basis === submissionBasis(rules, documents),
    }
  const busy = separate ? !plan.targets.length : rows.some((row) => row.state === 'active')

  const missing = uploading ? '等文件传完'
    : !documents.length ? '先选文件'
      : !separate && documents.length > MAX_DOCUMENTS ? `一次最多一起审 ${MAX_DOCUMENTS} 份，先移除几份`
        : toApply && templatesQuery.isLoading ? '正在加载模板'
          : checked.empty ? '先写至少一个审核点'
            : !rules || identityError ? '先改正标红的地方'
              : busy ? '正在审核，完成后可以再次提交' : ''

  const nameFor = (documentId: string) => ({ documentId, name: nameOfFile(documentId) ?? '文档' })

  const handleRun = async () => {
    if (!source || !rules) return
    if (plan.rerun && !(await confirm({ title: '重新审核', message: '这些文档已经按这套审核点审过，会重新审一遍。人工结论记在原来那次里，新结果没有。', confirmText: '重新审核' }))) return
    setRunError('')
    setRunning(true)
    try {
      if (separate) {
        const results = await reviewService.submitEach(plan.targets, source)
        const fresh = new Map<string, ReviewEntry>(results.map(({ documentId, jobId, error }) => [documentId, {
          documents: [nameFor(documentId)],
          jobId,
          basis: submissionBasis(rules, [alone(documentId)]),
          error: jobId ? undefined : describeApiError(error, '提交审核失败，请稍后重试'),
        }]))
        const next = documents.flatMap(({ documentId }) => fresh.get(documentId) ?? previous(documentId)?.entry ?? [])
        setRun(next)
        const first = results[0]?.documentId
        if (first && !fresh.has(selectedId ?? '')) {
          const file = files.find((item) => item.documentId === first)
          if (file) work.select(file.key)
        }
        const failed = [...fresh.values()].filter((entry) => entry.error)
        if (failed.length) setRunError(`${failed.length} 份文档提交失败：${failed[0].error}`)
        else setActiveTab('results')
      } else {
        const jobId = await reviewService.submit(documents, source)
        setRun([{ documents: documents.map((item) => nameFor(item.documentId)), jobId, basis: submissionBasis(rules, documents) }])
        setActiveTab('results')
      }
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    } catch (error) {
      setRunError(describeApiError(error, '提交审核失败，请稍后重试'))
    } finally {
      setRunning(false)
    }
  }

  const reloadTemplates = async () => {
    await queryClient.invalidateQueries({ queryKey: ['review-templates'] })
    void queryClient.invalidateQueries({ queryKey: ['configurations'] })
  }

  const saveAsTemplate = async () => {
    const name = newName?.trim()
    if (!name || !rules || !profile?.tenant_id) return
    setTemplateError('')
    setSavingTemplate(true)
    try {
      const code = generateTemplateCode()
      const created = await configurationsApi.createConfiguration({ tenant_id: profile.tenant_id, name, code, type: 'review', definition: { review: rules } })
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
    if (!(await confirm({ title: '更新模板', message: `「${template.name}」会发布新的一版，之后用它提交的都按新的审核点。`, confirmText: '更新模板' }))) return
    setTemplateError('')
    setSavingTemplate(true)
    try {
      await configurationsApi.updateConfiguration(template.id, { definition: { review: rules } })
      await configurationsApi.publishConfiguration(template.id)
      await reloadTemplates()
      toast('模板已更新')
    } catch (error) {
      setTemplateError(getApiErrorMessage(error, '更新模板失败，请稍后重试'))
    } finally {
      setSavingTemplate(false)
    }
  }

  const libraryShown = !toApply && checked.empty
  const libraryQuery = useQuery({
    queryKey: ['review-library'],
    queryFn: () => reviewService.library(),
    staleTime: Infinity,
  })
  const library = libraryQuery.data ?? []

  /** 换成现成清单或模板；只有自己写过或改过的内容会丢时才问。 */
  const applyList = async (value: string, name: string, next: ReviewRules) => {
    if (unsavedDraft(draft, [...templates, ...library].map((item) => item.rules))
      && !(await confirm({ title: '换清单', message: `会用「${name}」替换现在写的审核点和补充说明。`, confirmText: '替换' }))) return
    setDraft(draftFromReviewRules(next))
    setTemplateCode(value)
    setToApply('')
  }
  const applyStarter = (starter: ReviewStarter) => applyList(STARTER + starter.id, starter.name, starter.rules)

  const addDrafted = (checks: Check[]) => {
    const next = appendChecks(draft.checks, checks)
    patch({ checks: next.checks })
    if (library.some((item) => STARTER + item.id === templateCode)) setTemplateCode('')
    toast(next.skipped ? `加了 ${next.added} 条，${next.skipped} 条和清单里重名，没有重复添加` : `加了 ${next.added} 条`)
  }

  const replaceDrafted = async (checks: Check[]) => {
    if (ownChecks(draft.checks, [...templates.map((item) => item.rules), ...library.map((item) => item.rules)])
      && !(await confirm({ title: '替换清单', message: '现在写的审核点会被起草出来的替换。', confirmText: '替换' }))) return false
    patch({ checks: appendChecks([], checks).checks })
    setTemplateCode('')
    setToApply('')
    return true
  }

  const shownPage = view.documentId === selectedId ? view.page : 1
  const marks = view.documentId === selectedId && view.markPage === shownPage ? view.marks : undefined

  const pickFile = (document: { documentId: string; name: string }) => {
    const file = files.find((item) => item.documentId === document.documentId)
    // 文件被移出列表了就加回来。
    if (file) work.select(file.key)
    else addDocuments([document])
  }

  const showQuote = (evidence: Evidence) => {
    pickFile({ documentId: evidence.document_id, name: stored?.documents.find((item) => item.document_id === evidence.document_id)?.display_name ?? '文档' })
    setView({ documentId: evidence.document_id, page: evidence.page, markPage: evidence.page, marks: evidence.box ? [evidence.box] : [] })
    // 手机上原文和结果只显示一个，点了引文就切过去。
    work.setPane('source')
  }

  const decide = async (jobId: string, action: () => Promise<unknown>) => {
    await action()
    await queryClient.invalidateQueries({ queryKey: ['review-result', jobId] })
  }

  const exportAll = () => downloadText('审核结果.csv', toCsv(reviewTableRowsByFile(rows.flatMap(({ entry, result }) => (result.data ? [{
    name: entry.documents[0].name,
    checks: result.data.result.checks,
    decisions: result.data.decisions,
    documentNames: shortNames(result.data.documents),
  }] : [])))), 'text/csv')

  const patch = (value: Partial<ReviewDraft>) => setDraft((current) => ({ ...current, ...value }))
  const absent = documents.length ? missingLabels(draft.documentLabels, documents) : []

  const build = (
    <section className="space-y-5">
      {restoreError && <Notice tone="error">{restoreError}</Notice>}
      <div className="space-y-1.5">
        <div className="flex flex-wrap items-end gap-2">
          <Field label="审核清单" className="min-w-48 max-w-md flex-1">
            <Select
              value={template?.code ?? (library.some((item) => STARTER + item.id === templateCode) ? templateCode : '')}
              onChange={(code) => {
                const starter = library.find((item) => STARTER + item.id === code)
                const next = templates.find((item) => item.code === code)
                if (starter) void applyStarter(starter)
                else if (next) void applyList(code, next.name, next.rules)
                else {
                  // “自己写”：内容留着不动
                  setTemplateCode(code)
                  setToApply('')
                }
              }}
              options={[
                { value: '', label: '自己写' },
                ...templates.map((item) => ({ value: item.code, label: item.name })),
                ...library.map((item) => ({ value: STARTER + item.id, label: `${item.name}（现成清单）` })),
              ]}
            />
          </Field>
          <Button variant="secondary" onClick={() => setDrafting(true)}>从制度或范本起草</Button>
        </div>
        {templatesQuery.isError ? <p role="alert" className="text-xs text-error-600">模板加载失败</p>
          : template && !untouched && <p className="text-xs text-text-muted">已改动，按下面的审核点提交</p>}
      </div>
      {templatesQuery.isError && <Button variant="link" onClick={() => void templatesQuery.refetch()}>重新加载</Button>}
      {linkedTemplate && templateCode === linkedTemplate && templatesQuery.isSuccess && !template && (
        <Notice tone="warning">这个模板还没发布或已经归档，这里只能用已发布的模板。</Notice>
      )}
      {libraryShown && !!library.length && (
        <div className="space-y-1">
          <p className="text-sm font-medium">从现成清单开始</p>
          <ul className="divide-y divide-border-default">
            {library.map((starter) => (
              <li key={starter.id}>
                <Button variant="ghost" className="h-auto w-full flex-col items-start gap-0 whitespace-normal px-1 py-2 text-left font-normal text-text-primary" onClick={() => void applyStarter(starter)}>
                  <span className="font-medium">{starter.name}</span>
                  <span className="text-text-secondary">{starter.description}</span>
                </Button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {libraryShown && libraryQuery.isError && <Notice tone="warning" action={<Button variant="secondary" size="sm" onClick={() => void libraryQuery.refetch()}>重试</Button>}>现成清单加载失败。</Notice>}
      {documents.length > 1 && (
        <Segmented label="几份文档怎么审" options={MODES} value={separate ? 'separately' : 'together'} onChange={setPickedMode} />
      )}
      {!separate && documents.length > 0 && (documents.length > 1 || draft.documentLabels.length > 0) && (
        <div className="space-y-2">
          <p className="text-sm font-medium">每份文档是什么</p>
          <datalist id="review-labels">{draft.documentLabels.map((label) => <option key={label} value={label} />)}</datalist>
          <ul className="space-y-2">
            {documents.map(({ documentId }) => (
              <li key={documentId} className="flex items-center gap-2 text-sm">
                <span className="min-w-0 flex-1 truncate" title={nameOfFile(documentId)}>{nameOfFile(documentId)}</span>
                <span className="text-text-muted" aria-hidden="true">→</span>
                <Input
                  className="w-40 shrink-0"
                  list="review-labels"
                  maxLength={LABEL_MAX}
                  aria-label={`${nameOfFile(documentId)} 的身份`}
                  placeholder={draft.documentLabels.length ? '选或填' : '例如 发票'}
                  value={shownLabels[documentId] ?? ''}
                  onChange={(event) => setLabels((current) => ({ ...current, [documentId]: event.target.value }))}
                />
              </li>
            ))}
          </ul>
          {identityError && <p role="alert" className="text-xs text-error-600">{identityError}</p>}
          {absent.length > 0 && <p className="text-sm text-text-secondary">还缺：{absent.join('、')}</p>}
        </div>
      )}
      <CheckEditor checks={draft.checks} errors={checked.rowErrors} onChange={(checks) => patch({ checks })} />
      <Field label="补充说明" hint="写明站在哪一方、什么情况算例外" error={checked.instructionsError}>
        <Textarea value={draft.instructions} onChange={(event) => patch({ instructions: event.target.value })} />
      </Field>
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
        {separate && plan.targets.length ? `${plan.rerun ? '重新审核' : '审核'} ${plan.targets.length} 份文档` : plan.rerun ? '重新审核' : '开始审核'}
      </Button>
      <span className="text-sm text-text-secondary">{missing || (separate ? '每份文档各出一份结果' : documents.length > 1 ? `${documents.length} 份文档一起审，出一份结果` : '')}</span>
    </>
  )

  const resultsView = !rows.length ? (
    linkedJob && !restoreError ? <div className="p-5"><RowsSkeleton /></div>
      : <EmptyState title="还没有结果" body="写好审核点、选好文档，提交后结果会显示在这里。" action={<Button variant="secondary" onClick={() => setActiveTab('build')}>去设置</Button>} />
  ) : (
    <div className="min-h-0 flex-1 space-y-4 overflow-auto p-5">
      {rows.length > 1 && <ReviewRunTable rows={rows} shown={shown} onSelect={pickFile} />}
      {rows.some((row) => row.pollFailed) && <Notice tone="warning">任务状态刷新失败，仍在重试。</Notice>}
      {!shown && <p className="text-sm text-text-secondary">左边这份还没有提交审核。</p>}
      {shown?.state === 'failed' && <Notice tone="error">{shown.error || '审核失败，没有结果。'}</Notice>}
      {shown?.state === 'active' && <Notice>{shown.stage === 'parsing' || shown.stage === 'llm' ? stageLabel(shown.stage, 'review') : '正在审核'}，完成后自动显示。</Notice>}
      {(shown?.state === 'active' || shown?.result.isLoading) && <RowsSkeleton />}
      {shown?.result.isError && (
        <Notice tone="error" action={<Button variant="secondary" size="sm" onClick={() => void shown.result.refetch()}>重试</Button>}>
          结果加载失败：{getApiErrorMessage(shown.result.error, '请稍后重试')}
        </Notice>
      )}
      {shown?.result.isSuccess && !stored && <Notice>任务已完成，但结果暂时读不到，请刷新重试。</Notice>}
      {stored && (
        <ReviewResultView
          key={stored.job_id}
          result={stored.result}
          decisions={stored.decisions}
          documentNames={documentNames}
          onShowQuote={showQuote}
          onDecide={(checkNo, status, note) => decide(stored.job_id, () => reviewService.decide(stored.job_id, checkNo, status, note))}
          onWithdraw={(checkNo) => decide(stored.job_id, () => reviewService.withdraw(stored.job_id, checkNo))}
          onExportTable={rows.length > 1 ? exportAll : undefined}
          extraExport={<AnnotatedExport jobId={stored.job_id} documents={stored.documents.map((item) => ({ documentId: item.document_id, name: item.display_name }))} />}
        />
      )}
    </div>
  )

  // 分开审时一次请求只带一份。
  const exampleDocuments = !documents.length ? [{ documentId: '', label: null }] : separate ? [alone(documents[0].documentId)] : documents
  const snippets = reviewCallSnippets(reviewFormFields(source ?? { rules: EXAMPLE_RULES }, exampleDocuments), exampleDocuments.length)

  return (
    <>
      <Workspace
        id="review"
        tab={activeTab}
        onTabChange={setActiveTab}
        build={build}
        footer={footer}
        results={resultsView}
        pane={work.pane}
        onPaneChange={work.setPane}
        source={(
          <FilesPane work={work} verb="审核">
            {selectedId && (
              <PageViewer
                key={selectedId}
                documentId={selectedId}
                fileName={selected!.name}
                page={shownPage}
                pageCount={stored?.result.documents.find((item) => item.document_id === selectedId)?.page_count}
                onPageChange={(page) => setView((current) => ({ ...(current.documentId === selectedId ? current : { documentId: selectedId }), page }))}
                marks={marks}
              />
            )}
          </FilesPane>
        )}
        code={<CodeTabs snippets={{ curl: snippets.curl, python: snippets.python, javascript: snippets.typescript }} />}
      />
      {drafting && <DraftChecksDialog onAdd={addDrafted} onReplace={replaceDrafted} onClose={() => setDrafting(false)} />}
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
