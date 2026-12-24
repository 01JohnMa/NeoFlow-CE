import type { ConfigurationRevision } from '@/types'
import { Badge } from '@/components/ui/badge'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { formatDate } from '@/lib/utils'

export function RevisionsTab({
  revisions,
  currentRevisionId,
  loading,
}: {
  revisions: ConfigurationRevision[]
  currentRevisionId: string | null
  loading: boolean
}) {
  if (loading) return <RowsSkeleton />
  if (revisions.length === 0) return <EmptyState title="还没有发布过" body="每次发布会留下一个版本，之后可以在这里查看当时的字段。" />

  return (
    <ul className="divide-y divide-border-default">
      {revisions.map((revision) => {
        const definition = revision.definition
        const fields = definition?.data_schema ? Object.keys(definition.data_schema.properties ?? {}).length : definition?.fields?.length ?? 0
        return (
          <li key={revision.id} className="py-4">
            <div className="flex flex-wrap items-center gap-3 text-sm">
              <span className="font-medium">第 {revision.revision_number} 版</span>
              {revision.id === currentRevisionId && <Badge tone="accent">使用中</Badge>}
              <span className="text-text-secondary">{fields} 个字段</span>
              <span className="ml-auto tabular-nums text-text-secondary">{formatDate(revision.published_at ?? revision.created_at)}</span>
            </div>
            <details className="mt-2">
              <summary className="w-fit cursor-pointer text-sm text-primary-700">查看定义</summary>
              <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-words rounded bg-bg-secondary p-4 font-mono text-xs text-text-secondary">
                {JSON.stringify(definition ?? {}, null, 2)}
              </pre>
            </details>
          </li>
        )
      })}
    </ul>
  )
}
