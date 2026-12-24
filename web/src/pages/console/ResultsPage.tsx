import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { useListParams, useSearchText } from '@/hooks/useListParams'
import { useProfile } from '@/hooks/useProfile'
import { getMyExtractConfiguration, listMyPublishedExtractConfigurations } from '@/services/configurations'
import { listAllTemplateResults, listTemplateResults } from '@/services/results'
import { usePageChrome } from '@/components/layout/pageChrome'
import { ApiAlert, UnboundTenant } from '@/components/console/feedback'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { NoMatches } from '@/components/console/FilterBar'
import { Button, buttonClass } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { SearchInput } from '@/components/ui/input'
import { Select } from '@/components/ui/select'
import { Table } from '@/components/ui/table'
import { Toolbar } from '@/components/ui/toolbar'
import { Pagination } from '@/components/ui/pagination'
import { StatusBadge } from '@/components/ui/status-badge'
import { toast } from '@/components/ui/toastStore'
import { getApiErrorMessage } from '@/lib/apiError'
import { downloadText, toCsv } from '@/lib/resultExport'
import { buildResultTable, cellText, emptyColumns, exportRows } from '@/lib/resultTable'
import { cn, formatDate } from '@/lib/utils'

const PAGE_SIZE = 20
const CRUMBS = [{ label: '抽取结果' }]
const HEAD = 'sticky top-0 border-b border-border-default bg-bg-secondary px-3 py-2 text-xs font-normal text-text-muted'
const CELL = 'border-b border-border-default px-3 py-2 align-top group-last:border-b-0 group-hover:bg-bg-hover'
const FIRST = 'sticky left-0 border-r'

export function ResultsPage() {
  const { profile, isTenantAdmin } = useProfile()
  const tenantId = profile?.tenant_id
  const { params, setFilters, setPage, page } = useListParams()
  const q = params.get('q') || ''
  const commitSearch = useCallback((value: string) => setFilters({ q: value }), [setFilters])
  const [search, setSearch] = useSearchText(q, commitSearch)
  const [showEmpty, setShowEmpty] = useState(false)
  const [progress, setProgress] = useState<string | null>(null)
  usePageChrome('抽取结果', CRUMBS)

  const templates = useQuery({
    queryKey: ['workbench-templates', tenantId],
    queryFn: () => listMyPublishedExtractConfigurations(),
    enabled: !!tenantId,
  })
  const wanted = params.get('template')
  const template = templates.data?.find((item) => item.code === wanted) ?? templates.data?.[0]
  const code = template?.code
  const definition = useQuery({
    queryKey: ['template-definition', tenantId, code],
    queryFn: () => getMyExtractConfiguration(code!),
    enabled: !!code,
  })
  const results = useQuery({
    queryKey: ['template-results', tenantId, code, page, q],
    queryFn: () => listTemplateResults(code!, { page, limit: PAGE_SIZE, q: q || undefined }),
    enabled: !!code,
    // 刚提交完跳过来时不能拿缓存里的旧列表。
    staleTime: 0,
    // 翻页和搜索时保留旧行；换模板时字段不同，不能沿用。
    placeholderData: (previous, query) => (query?.queryKey[2] === code ? previous : undefined),
    refetchInterval: (query) => (query.state.data?.active ? 3000 : false),
  })

  const total = results.data?.total ?? 0
  const emptyPage = !!results.data && !results.isPlaceholderData && page > 1 && results.data.data.length === 0
  useEffect(() => {
    if (emptyPage) setPage(Math.ceil(total / PAGE_SIZE) || 1)
  }, [emptyPage, total, setPage])

  const table = useMemo(
    () => (definition.data && results.data ? buildResultTable(definition.data, results.data.data) : null),
    [definition.data, results.data],
  )
  const empty = table ? emptyColumns(table.columns, table.rows) : new Set<string>()
  const columns = table?.columns.filter((column) => showEmpty || !empty.has(column.key)) ?? []

  const exportCsv = async () => {
    if (!template || !definition.data) return
    setProgress('导出中')
    try {
      const all = await listAllTemplateResults(template.code, q || undefined, (loaded, count) => setProgress(`导出中 ${loaded}/${count}`))
      const rows = exportRows(definition.data, all, formatDate)
      if (rows.length === 1) toast('还没有已完成的结果可导出。')
      else downloadText(`${template.name}.csv`, toCsv(rows), 'text/csv')
    } catch (error) {
      toast(getApiErrorMessage(error, '导出失败，请重试'))
    } finally {
      setProgress(null)
    }
  }

  if (!profile) return <RowsSkeleton />
  if (!tenantId) return <UnboundTenant />
  if (templates.isError) return <ApiAlert error={templates.error} fallback="模板加载失败" onRetry={() => void templates.refetch()} />
  if (!templates.data) return <RowsSkeleton />
  if (!template) {
    return (
      <EmptyState
        title="还没有可用的模板"
        body={isTenantAdmin ? '发布一个抽取模板后，结果会按模板汇总在这里。' : '请联系租户管理员发布抽取模板。'}
        action={isTenantAdmin && <Link to="/configurations" className={buttonClass()}>新建模板</Link>}
      />
    )
  }

  const error = definition.error ?? results.error

  return (
    <div className="flex h-full flex-col gap-4">
      <Toolbar>
        <Select aria-label="抽取模板" className="w-full sm:w-64" value={template.code} onChange={(value) => setFilters({ template: value })} options={templates.data.map((item) => ({ value: item.code, label: item.name }))} />
        <SearchInput aria-label="搜索文件名" placeholder="搜索文件名" maxLength={200} value={search} onChange={(event) => setSearch(event.target.value)} className="w-full sm:w-56" />
        {empty.size > 0 && <Checkbox className="ml-1" label={`显示 ${empty.size} 个空列`} checked={showEmpty} onChange={(event) => setShowEmpty(event.target.checked)} />}
        <Button className="ml-auto" loading={progress !== null} disabled={!definition.data || total === 0} onClick={() => void exportCsv()}>
          {progress ?? '导出表格'}
        </Button>
      </Toolbar>

      {error && <ApiAlert error={error} fallback="结果加载失败" onRetry={() => { void definition.refetch(); void results.refetch() }} />}

      {!table ? (error ? null : <RowsSkeleton />) : total === 0 ? (
        q
          ? <NoMatches onClear={() => setFilters({ q: null })} />
          : <EmptyState title="还没有抽取结果" body="勾选文档，用这个模板抽取，结果会汇总在这里。" action={<Link to="/documents" className={buttonClass()}>去选文档</Link>} />
      ) : (
        <>
            <Table fill stale={results.isPlaceholderData} className="w-max min-w-full border-separate border-spacing-0">
              <thead>
                <tr>
                  <th scope="col" className={cn(HEAD, FIRST, 'z-20')}>文件名</th>
                  {columns.map((column) => (
                    <th key={column.key} scope="col" className={cn(HEAD, 'z-10', column.numeric && 'text-right')}>
                      <div className={cn('min-w-[116px] max-w-[256px] truncate', column.numeric && 'ml-auto')} title={column.label}>{column.label}</div>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {table.rows.map((row) => (
                  <tr key={row.id} className="group">
                    <th scope="row" className={cn(CELL, FIRST, 'z-[5] bg-bg-card font-normal')}>
                      <div className="w-[132px] sm:w-[220px]">
                        <Link to={`/jobs/${row.source.job_id}`} className="block truncate font-medium" title={row.source.document_name}>{row.source.document_name}</Link>
                        {row.source.status === 'completed' && (
                          <span className="block text-xs tabular-nums text-text-muted">
                            {row.section && `${row.section}，`}找到 {table.columns.filter((column) => cellText(row, column.key)).length} / {table.columns.length}
                          </span>
                        )}
                      </div>
                    </th>
                    {row.source.status !== 'completed' ? (
                      <td colSpan={columns.length || 1} className={CELL}>
                        <div className="flex max-w-[200px] items-start gap-2 sm:max-w-[560px]">
                          <StatusBadge status={row.source.status} />
                          {row.source.status === 'failed' && row.source.error && (
                            <span className="line-clamp-3 break-words text-text-secondary" title={row.source.error}>{row.source.error}</span>
                          )}
                        </div>
                      </td>
                    ) : columns.map((column) => {
                      const text = cellText(row, column.key)
                      return (
                        <td key={column.key} className={cn(CELL, column.numeric && 'text-right tabular-nums')}>
                          <div className={cn('min-w-[116px] max-w-[256px]', column.numeric && 'ml-auto')}>
                            {text && (
                              <Link
                                to={`/jobs/${row.source.job_id}?field=${encodeURIComponent(row.cells[column.key].path)}`}
                                className="line-clamp-2 whitespace-pre-line break-words hover:text-primary-700"
                                title={text}
                              >
                                {text}
                              </Link>
                            )}
                          </div>
                        </td>
                      )
                    })}
                  </tr>
                ))}
              </tbody>
            </Table>
          <Pagination page={page} pageSize={PAGE_SIZE} total={total} onChange={setPage} />
        </>
      )}
    </div>
  )
}
