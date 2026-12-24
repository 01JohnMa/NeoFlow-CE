import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { useJobLabels } from '@/hooks/useJobLabels'
import { useProfile } from '@/hooks/useProfile'
import { listJobs, listJobsPage } from '@/services/jobs'
import { usePageChrome } from '@/components/layout/pageChrome'
import { CapabilitySample } from '@/components/console/CapabilitySample'
import { ApiAlert, UnboundTenant } from '@/components/console/feedback'
import { RowsSkeleton } from '@/components/ui/empty-state'
import { EntryCard } from '@/components/ui/entry-card'
import { Notice } from '@/components/ui/notice'
import { SectionTitle } from '@/components/ui/panel'
import { StatusBadge } from '@/components/ui/status-badge'
import { Table, TD, TR } from '@/components/ui/table'
import { CAPABILITIES } from '@/config/capabilities'
import { daysAgo } from '@/lib/listParams'
import { capabilityLabel, isActiveJob, jobCapability, moreDocumentsText } from '@/lib/workbench'
import { formatDate } from '@/lib/utils'

const CRUMBS = [{ label: '工作台' }]

export function HomePage() {
  const { profile } = useProfile()
  const tenantId = profile?.tenant_id
  usePageChrome('工作台', CRUMBS)

  const jobs = useQuery({
    queryKey: ['workbench-jobs', tenantId],
    queryFn: () => listJobs({ limit: 8 }),
    enabled: !!tenantId,
    refetchInterval: (query) => (query.state.data?.some(isActiveJob) ? 2000 : false),
  })
  const failed = useQuery({
    queryKey: ['workbench-failed', tenantId],
    queryFn: () => listJobsPage({ status: 'failed', created_from: daysAgo(7), limit: 1 }),
    enabled: !!tenantId,
  })
  const recent = jobs.data ?? []
  const labels = useJobLabels(recent)
  const failures = failed.data?.total ?? 0

  if (!profile) return <RowsSkeleton />
  if (!tenantId) return <UnboundTenant />

  return (
    <div className="max-w-6xl space-y-8">
      <div className="space-y-3">
        <div className="grid gap-4 md:grid-cols-2">
          {CAPABILITIES.map(({ name, href, icon, summary }) => (
            <EntryCard key={href} to={href} icon={icon} title={name} summary={summary}>
              <CapabilitySample href={href} />
            </EntryCard>
          ))}
        </div>
        {failures > 0 && (
          <Notice tone="warning" action={<Link to="/jobs?status=failed&range=7" className="shrink-0 font-medium text-primary-700 hover:underline">查看</Link>}>
            近 7 日有 {failures} 个任务失败
          </Notice>
        )}
      </div>

      <section>
        <SectionTitle action={recent.length > 0 && <Link to="/jobs" className="text-sm text-primary-700 hover:underline">全部记录</Link>}>最近任务</SectionTitle>
        {jobs.isError && <ApiAlert error={jobs.error} fallback="记录加载失败" onRetry={() => void jobs.refetch()} />}
        {jobs.isLoading ? <RowsSkeleton rows={4} /> : recent.length === 0 ? (
          <p className="py-6 text-sm text-text-secondary">处理过的文档会列在这里。</p>
        ) : (
          <Table>
            <tbody>
              {recent.map((job) => (
                <TR key={job.job_id}>
                  <TD main><Link to={`/jobs/${job.job_id}`} className="block truncate hover:underline">{labels.documentName(job.document_ids?.[0])}{moreDocumentsText(job)}</Link></TD>
                  <TD muted>{capabilityLabel(jobCapability(job))}</TD>
                  <TD muted className="hidden max-w-[220px] truncate lg:table-cell">{labels.templateName(job)}</TD>
                  <TD muted className="text-right tabular-nums">{job.status === 'completed' ? formatDate(job.created_at) : <StatusBadge status={job.status} title={job.error || undefined} />}</TD>
                </TR>
              ))}
            </tbody>
          </Table>
        )}
      </section>
    </div>
  )
}
