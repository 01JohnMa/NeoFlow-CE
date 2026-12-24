import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { documentsService } from '@/services/documents'
import { parseService } from '@/services/parse'
import { extractService } from '@/services/extract'
import { listMyPublishedExtractConfigurations } from '@/services/configurations'
import { useDeleteDocument, useDocumentList } from '@/hooks/useDocuments'
import { useProfile } from '@/hooks/useProfile'
import { useListParams, useSearchText } from '@/hooks/useListParams'
import { NoMatches, RangeFilter } from '@/components/console/FilterBar'
import { Dialog } from '@/components/ui/dialog'
import { Menu } from '@/components/ui/menu'
import { Pagination } from '@/components/ui/pagination'
import { StatusBadge } from '@/components/ui/status-badge'
import { daysAgo } from '@/lib/listParams'
import { MAX_DOCUMENTS } from '@/lib/review'
import { CUSTOM_FIELDS_LABEL } from '@/lib/workbench'
import { Download, FileSearch, ListChecks, MoreHorizontal, Pencil, Scissors, Tags, TextCursorInput, Trash2 } from 'lucide-react'
import { usePageChrome } from '@/components/layout/pageChrome'
import { ApiAlert, UnboundTenant } from '@/components/console/feedback'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { RenameDialog } from '@/components/document/RenameDialog'
import { UploadPanel } from '@/components/console/UploadPanel'
import { Button } from '@/components/ui/button'
import { SearchInput } from '@/components/ui/input'
import { Checkbox } from '@/components/ui/checkbox'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import { SelectionBar, Toolbar } from '@/components/ui/toolbar'
import { Modal } from '@/components/ui/modal'
import { toast } from '@/components/ui/toastStore'
import { shouldHideDownloadForType } from '@/config/features'
import { getApiErrorMessage } from '@/lib/apiError'
import { formatDate } from '@/lib/utils'
import type { Document } from '@/types'

const PAGE_SIZE = 20
const CRUMBS = [{ label: '文档' }]
const ACTIVITIES = [
  { value: '', label: '全部文档' },
  { value: 'extracted', label: '抽取过' },
  { value: 'parsed', label: '已解析' },
  { value: 'unparsed', label: '未解析' },
] as const

function displayName(doc: Document) {
  return doc.display_name || doc.original_file_name || doc.file_name
}

export function DocumentsPage() {
  const { profile } = useProfile()
  const navigate = useNavigate()
  const { params, setParams, setFilters, setPage, page } = useListParams()
  const uploadOpen = params.get('upload') === '1'
  const q = params.get('q') || ''
  const activity = ACTIVITIES.find((item) => item.value === params.get('activity'))?.value || undefined
  const range = params.get('range') || ''
  const filtered = !!(q || activity || range)
  const commitSearch = useCallback((value: string) => setFilters({ q: value }), [setFilters])
  const [search, setSearch] = useSearchText(q, commitSearch)
  const [selected, setSelected] = useState<string[]>([])
  const [renaming, setRenaming] = useState<Document | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [batchTemplate, setBatchTemplate] = useState('')
  const [extracting, setExtracting] = useState(false)
  const [deleteIds, setDeleteIds] = useState<string[] | null>(null)

  const setUpload = useCallback((open: boolean) => {
    setParams((current) => {
      const next = new URLSearchParams(current)
      if (open) next.set('upload', '1')
      else next.delete('upload')
      return next
    })
  }, [setParams])
  const actions = useMemo(() => <Button onClick={() => setUpload(true)}>上传文档</Button>, [setUpload])
  usePageChrome('文档', CRUMBS, actions)

  const list = useDocumentList({
    page,
    limit: PAGE_SIZE,
    q: q || undefined,
    activity,
    created_from: daysAgo(range),
  })
  const total = list.data?.total ?? 0
  const emptyPage = !!list.data && !list.isPlaceholderData && page > 1 && list.data.items.length === 0
  useEffect(() => {
    if (emptyPage) setPage(Math.ceil(total / PAGE_SIZE) || 1)
  }, [emptyPage, total, setPage])
  // 勾选只在当前这一页有效，换页或换条件就清掉，免得批量操作带上看不见的文档。
  const view = `${page}|${q}|${activity}|${range}`
  const [selectedView, setSelectedView] = useState(view)
  if (selectedView !== view) {
    setSelectedView(view)
    setSelected([])
  }
  const templates = useQuery({
    queryKey: ['document-templates', profile?.tenant_id],
    queryFn: () => listMyPublishedExtractConfigurations(),
    enabled: !!profile?.tenant_id,
  })
  const remove = useDeleteDocument()

  if (profile && !profile.tenant_id) return <UnboundTenant />

  const items = list.data?.items || []
  const allChecked = items.length > 0 && items.every((doc) => selected.includes(doc.id))

  const toggle = (id: string) => {
    setSelected((current) => current.includes(id) ? current.filter((item) => item !== id) : [...current, id])
  }

  const deleteLabel = (ids: string[]) => {
    if (ids.length > 1) return `这 ${ids.length} 份文档`
    const target = (list.data?.items || []).find((doc) => doc.id === ids[0])
    return target ? `「${displayName(target)}」` : '这份文档'
  }

  const confirmDelete = async () => {
    const ids = deleteIds
    if (!ids) return
    setDeleteIds(null)
    const results = await Promise.allSettled(ids.map((id) => remove.mutateAsync(id)))
    const failures = results.filter((result): result is PromiseRejectedResult => result.status === 'rejected')
    setSelected((current) => current.filter((id) => !ids.some((deleted, index) => deleted === id && results[index].status === 'fulfilled')))
    if (failures.length === 0) {
      toast(`已删除 ${ids.length} 份文档。`)
    } else if (ids.length === 1) {
      toast(getApiErrorMessage(failures[0].reason, '删除失败，请稍后重试'))
    } else {
      toast(`${failures.length} 份文档删除失败（${getApiErrorMessage(failures[0].reason, '请稍后重试')}），其余已删除。`)
    }
  }

  const runBatchParse = async () => {
    setNotice(null)
    try {
      const result = await parseService.createJobs({ document_ids: [...selected].sort() })
      setNotice(`已提交 ${result.job_ids.length} 个解析任务。`)
      setSelected([])
    } catch (error) {
      setNotice(getApiErrorMessage(error, '批量解析失败'))
    }
  }

  const runBatchExtract = async () => {
    if (!batchTemplate) {
      setNotice('请先选择一个模板。')
      return
    }
    setNotice(null)
    setExtracting(true)
    const { submitted, failed } = await extractService.submitEach(batchTemplate, [...selected].sort())
    setExtracting(false)
    if (!failed.length) {
      navigate(`/results?template=${encodeURIComponent(batchTemplate)}`)
      return
    }
    // 只留下失败的勾选，方便直接重试。
    setSelected(failed.map((item) => item.documentId))
    const reasons = [...new Set(failed.map((item) => getApiErrorMessage(item.error, '请稍后重试')))]
    setNotice(`${submitted.length ? `已提交 ${submitted.length} 份，` : ''}${failed.length} 份提交失败：${reasons.join('；')}`)
  }

  return (
    <div className="space-y-4">
      {selected.length > 0 ? (
        <SelectionBar count={selected.length} unit="份" onClear={() => setSelected([])}>
          <Select
            aria-label="抽取模板"
            className="w-56"
            placeholder="选择模板"
            value={batchTemplate}
            onChange={setBatchTemplate}
            options={(templates.data || []).map((template) => ({ value: template.code, label: template.name }))}
          />
          <Button loading={extracting} disabled={!batchTemplate} onClick={() => void runBatchExtract()}>抽取</Button>
          <Button variant="secondary" onClick={() => void runBatchParse()}>解析</Button>
          <Button variant="secondary" disabled={selected.length > MAX_DOCUMENTS} onClick={() => navigate(`/review?documents=${selected.join(',')}`)}>
            {selected.length > MAX_DOCUMENTS ? `审核（最多 ${MAX_DOCUMENTS} 份）` : '审核'}
          </Button>
          {/* 按勾选的先后当原来的、新的；进去还能交换。 */}
          {selected.length === 2 && <Button variant="secondary" onClick={() => navigate(`/compare?documents=${selected.join(',')}`)}>比对</Button>}
          <Button variant="secondary" onClick={() => setDeleteIds([...selected])}>删除</Button>
        </SelectionBar>
      ) : (
        <Toolbar>
          <SearchInput aria-label="搜索文件名" placeholder="搜索文件名" value={search} onChange={(event) => setSearch(event.target.value)} className="w-full sm:w-64" />
          <Select aria-label="文档范围" className="w-32" options={ACTIVITIES} value={activity ?? ''} onChange={(value) => setFilters({ activity: value })} />
          <RangeFilter value={range} onChange={(value) => setFilters({ range: value })} />
        </Toolbar>
      )}
      {notice && <Notice>{notice}</Notice>}
      {list.isError && <ApiAlert error={list.error} fallback="文档列表加载失败" onRetry={() => void list.refetch()} />}
      {!list.data ? (!list.isError && <RowsSkeleton />) : total === 0 ? (
        filtered
          ? <NoMatches onClear={() => setFilters({ q: null, activity: null, range: null })} />
          : <EmptyState title="还没有文档" body="上传 PDF、Word 或图片，就可以解析或按模板抽取。" action={<Button onClick={() => setUpload(true)}>上传文档</Button>} />
      ) : (
        <>
          <Table stale={list.isPlaceholderData}>
            <THead>
              <TH className="w-8"><Checkbox aria-label="选择当前页" checked={allChecked} onChange={() => setSelected(allChecked ? [] : items.map((doc) => doc.id))} /></TH>
              <TH>文件名</TH>
              <TH className="hidden lg:table-cell">最近抽取</TH>
              <TH className="hidden md:table-cell">上传时间</TH>
              <TH><span className="sr-only">操作</span></TH>
            </THead>
            <tbody>
              {items.map((doc) => (
                <TR key={doc.id} selected={selected.includes(doc.id)}>
                  <TD><Checkbox aria-label={`选择 ${displayName(doc)}`} checked={selected.includes(doc.id)} onChange={() => toggle(doc.id)} /></TD>
                  <TD main>
                    <span className="flex items-center gap-2">
                      <Link to={`/documents/${doc.id}`} className="truncate hover:underline" title={displayName(doc)}>{displayName(doc)}</Link>
                      {!doc.activity?.parsed && (doc.status === 'failed' || doc.status === 'processing' || doc.status === 'queued') && <StatusBadge status={doc.status} title={doc.error_message || undefined} />}
                    </span>
                  </TD>
                  <TD muted className="hidden max-w-[240px] truncate lg:table-cell">
                    {doc.activity?.last_extract_at ? doc.activity.last_extract_name || doc.activity.last_extract_code || CUSTOM_FIELDS_LABEL : doc.activity?.parsed ? '只解析过' : ''}
                  </TD>
                  <TD muted className="hidden tabular-nums md:table-cell">{formatDate(doc.created_at)}</TD>
                  <TD className="text-right">
                    <Menu
                      label={`${displayName(doc)} 的操作`}
                      trigger={<MoreHorizontal className="h-4 w-4" />}
                      items={[
                        { label: '抽取', icon: <TextCursorInput className="h-4 w-4" />, to: `/extract?doc=${doc.id}` },
                        { label: '解析', icon: <FileSearch className="h-4 w-4" />, to: `/parse?doc=${doc.id}` },
                        { label: '分类', icon: <Tags className="h-4 w-4" />, to: `/classify?doc=${doc.id}` },
                        { label: '拆分', icon: <Scissors className="h-4 w-4" />, to: `/split?doc=${doc.id}` },
                        { label: '审核', icon: <ListChecks className="h-4 w-4" />, to: `/review?doc=${doc.id}` },
                        ...(shouldHideDownloadForType(doc.document_type) ? [] : [{ label: '下载原件', icon: <Download className="h-4 w-4" />, onSelect: () => void documentsService.download(doc.id, displayName(doc)).catch(() => toast('下载失败，请重试')) }]),
                        { label: '重命名', icon: <Pencil className="h-4 w-4" />, onSelect: () => setRenaming(doc) },
                        null,
                        { label: '删除', icon: <Trash2 className="h-4 w-4" />, destructive: true, onSelect: () => setDeleteIds([doc.id]) },
                      ]}
                    />
                  </TD>
                </TR>
              ))}
            </tbody>
          </Table>
          <Pagination page={page} pageSize={PAGE_SIZE} total={total} onChange={setPage} />
        </>
      )}

      {renaming && <RenameDialog documentId={renaming.id} name={displayName(renaming)} onClose={() => setRenaming(null)} />}

      <Modal
        open={deleteIds !== null}
        title="删除文档"
        message={deleteIds ? `确定删除${deleteLabel(deleteIds)}？删除后无法恢复，正在处理的文档不能删除。` : undefined}
        confirmText="删除"
        destructive
        onClose={() => setDeleteIds(null)}
        onConfirm={() => void confirmDelete()}
      />

      {uploadOpen && <Dialog title="上传文档" side="right" onClose={() => setUpload(false)}><UploadPanel onUploaded={() => setUpload(false)} /></Dialog>}
    </div>
  )
}
