import type { ReactNode } from 'react'

/** 空白页：一句话说明这里会有什么，再给出下一步。 */
export function EmptyState({ title, body, action }: { title: string; body?: ReactNode; action?: ReactNode }) {
  return (
    <div className="flex flex-col items-center px-6 py-16 text-center">
      <p className="text-base font-semibold text-text-primary">{title}</p>
      {body && <p className="mt-1 max-w-md text-sm text-text-secondary">{body}</p>}
      {action && <div className="mt-5">{action}</div>}
    </div>
  )
}

export function RowsSkeleton({ rows = 6 }: { rows?: number }) {
  return (
    <div aria-hidden="true">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="flex h-12 items-center border-b border-border-default">
          <div className="h-3 animate-pulse rounded bg-bg-tertiary" style={{ width: `${46 - (index % 3) * 9}%` }} />
        </div>
      ))}
    </div>
  )
}
