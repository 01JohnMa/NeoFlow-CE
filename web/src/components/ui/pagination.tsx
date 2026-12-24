import { ChevronLeft, ChevronRight } from 'lucide-react'
import { Button } from './button'

/** 只有一页时只报总数。 */
export function Pagination({ page, pageSize, total, onChange }: { page: number; pageSize: number; total: number; onChange: (page: number) => void }) {
  const pages = Math.max(1, Math.ceil(total / pageSize))
  return (
    <nav aria-label="分页" className="flex min-h-9 items-center justify-between gap-2 text-sm text-text-secondary">
      <span className="tabular-nums">共 {total} 条</span>
      {pages > 1 && (
        <span className="flex items-center gap-1">
          <Button size="icon-sm" variant="ghost" aria-label="上一页" disabled={page <= 1} onClick={() => onChange(page - 1)}><ChevronLeft className="h-4 w-4" /></Button>
          <span className="px-1 tabular-nums">第 {page} / {pages} 页</span>
          <Button size="icon-sm" variant="ghost" aria-label="下一页" disabled={page >= pages} onClick={() => onChange(page + 1)}><ChevronRight className="h-4 w-4" /></Button>
        </span>
      )}
    </nav>
  )
}
