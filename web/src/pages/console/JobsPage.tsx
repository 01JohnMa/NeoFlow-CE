import { useEffect } from 'react'
import { Link } from 'react-router-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { listJobsPage } from '@/services/jobs'
import { useJobLabels } from '@/hooks/useJobLabels'
import { useListParams } from '@/hooks/useListParams'
import { useProfile } from '@/hooks/useProfile'
import { usePageChrome } from '@/components/layout/pageChrome'
import { ApiAlert, UnboundTenant } from '@/components/console/feedback'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { NoMatches, RangeFilter, StatusFilter } from '@/components/console/FilterBar'
import { Pagination } from '@/components/ui/pagination'
import { Checkbox } from '@/components/ui/checkbox'
import { StatusBadge } from '@/components/ui/status-badge'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import { Segmented } from '@/components/ui/tabs'
import { Toolbar } from '@/components/ui/toolbar'
import { daysAgo } from '@/lib/listParams'
import { capabilityLabel, formatDuration, isActiveJob, jobCapability, jobDurationMs, moreDocumentsText, stageLabel } from '@/lib/workbench'
import { formatDate } from '@/lib/utils'

const CAPABILITIES = [
  { value: '', label: '全部' },
  { value: 'parse', label: '解析' },
  { value: 'extract', label: '抽取' },
  { value: 'classify', label: '分类' },
  { value: 'split', label: '拆分' },
  { value: 'review', label: '审核' },
  { value: 'compare', label: '比对' },
] as const
const CRUMBS = [{ label: '任务记录' }]
const PAGE_SIZE = 20

export function JobsPage() {
  const { profile, isTenantAdmin } = useProfile()
  const { params, setFilters, setPage, page } = useListParams()
  const capability = CAPABILITIES.find((item) => item.value === params.get('capability'))?.value ?? ''
  const status = params.get('status') || ''
  const range = params.get('range') || ''
  const mine = params.get('mine') === '1'
  usePageChrome('任务记录', CRUMBS)

  const jobs = useQuery({
    queryKey: ['jobs', capability, status, range, mine, page, profile?.tenant_id],
    queryFn: () => listJobsPage({
      capability: capability || undefined,
      status: status || undefined,
      created_from: daysAgo(range),
      created_by: mine ? profile?.user_id : undefined,
      limit: PAGE_SIZE,
      offset: (page - 1) * PAGE_SIZE,
    }),
    enabled: !!profile?.tenant_id,
    placeholderData: keepPreviousData,
    refetchInterval: (query) => (query.state.data?.data.some(isActiveJob) ? 2000 : false),
  })
  const rows = jobs.data?.data ?? []
  const total = jobs.data?.total ?? rows.length
  const labels = useJobLabels(rows)
  const filtered = !!(capability || status || range || mine)

  // 地址里的页码超出范围时退到最后一页。
  useEffect(() => {
    if (jobs.data && !jobs.isPlaceholderData && page > 1 && rows.length === 0) setPage(Math.ceil(total / PAGE_SIZE) || 1)
  }, [jobs.data, jobs.isPlaceholderData, page, rows.length, total, setPage])

  if (profile && !profile.tenant_id) return <UnboundTenant />

  return (
    <div className="space-y-4">
      <Toolbar>
        <Segmented label="任务类型" options={CAPABILITIES} value={capability} onChange={(value) => setFilters({ capability: value })} />
        <StatusFilter value={status} onChange={(value) => setFilters({ status: value })} />
        <RangeFilter value={range} onChange={(value) => setFilters({ range: value })} />
        {isTenantAdmin && <Checkbox className="ml-1" label="只看我发起的" checked={mine} onChange={(event) => setFilters({ mine: event.target.checked ? '1' : null })} />}
      </Toolbar>
      {jobs.isError && <ApiAlert error={jobs.error} fallback="任务加载失败" onRetry={() => void jobs.refetch()} />}
      {!jobs.data ? (!jobs.isError && <RowsSkeleton />) : total === 0 ? (
        filtered
          ? <NoMatches onClear={() => setFilters({ capability: null, status: null, range: null, mine: null })} />
          : <EmptyState title="还没有任务" body="处理一份文档后，过程会记在这里。" />
      ) : (
        <>
          <Table stale={jobs.isPlaceholderData}>
            <THead>
              <TH>文档</TH>
              <TH>状态</TH>
              <TH className="hidden sm:table-cell">类型</TH>
              <TH className="hidden lg:table-cell">模板</TH>
              <TH className="hidden text-right lg:table-cell">耗时</TH>
              <TH className="hidden md:table-cell">开始时间</TH>
            </THead>
            <tbody>
              {rows.map((job) => (
                <TR key={job.job_id}>
                  <TD main><Link to={`/jobs/${job.job_id}`} className="block truncate hover:underline">{labels.documentName(job.document_ids?.[0])}{moreDocumentsText(job)}</Link></TD>
                  <TD>
                    <StatusBadge status={job.status} title={job.error || undefined} />
                    {job.status === 'processing' && job.stage !== job.status && <span className="ml-1.5 hidden text-xs text-text-muted sm:inline">{stageLabel(job.stage, jobCapability(job))}</span>}
                  </TD>
                  <TD muted className="hidden sm:table-cell">{capabilityLabel(jobCapability(job))}</TD>
                  <TD muted className="hidden max-w-[240px] truncate lg:table-cell">{labels.templateName(job)}</TD>
                  <TD muted className="hidden text-right tabular-nums lg:table-cell">{formatDuration(jobDurationMs(job))}</TD>
                  <TD muted className="hidden tabular-nums md:table-cell">{formatDate(job.created_at)}</TD>
                </TR>
              ))}
            </tbody>
          </Table>
          <Pagination page={page} pageSize={PAGE_SIZE} total={total} onChange={setPage} />
        </>
      )}
    </div>
  )
}
