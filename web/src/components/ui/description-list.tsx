import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'

/** 名称和值成对的只读信息。值为空的项直接不显示。 */
export function DescriptionList({ items, className }: { items: { term: string; value: ReactNode }[]; className?: string }) {
  return (
    <dl className={cn('grid grid-cols-[auto_minmax(0,1fr)] gap-x-6 gap-y-2 text-sm', className)}>
      {items.filter((item) => item.value !== null && item.value !== undefined && item.value !== '').map((item) => (
        <div key={item.term} className="contents">
          <dt className="text-text-muted">{item.term}</dt>
          <dd className="break-words text-text-primary">{item.value}</dd>
        </div>
      ))}
    </dl>
  )
}
