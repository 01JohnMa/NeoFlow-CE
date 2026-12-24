import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'

/** 列表上方的一排搜索、筛选和操作；手机上搜索框独占一行。 */
export function Toolbar({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn('flex flex-wrap items-center gap-2', className)}>{children}</div>
}

/** 勾选若干行后取代工具条的批量操作栏。 */
export function SelectionBar({ count, unit = '项', onClear, children }: { count: number; unit?: string; onClear: () => void; children: ReactNode }) {
  return (
    <div role="region" aria-label="批量操作" className="flex flex-wrap items-center gap-2">
      <span className="mr-1 text-sm font-medium">已选 {count} {unit}</span>
      {children}
      <button type="button" className="h-9 rounded px-2 text-sm text-text-secondary hover:bg-bg-hover" onClick={onClear}>取消选择</button>
    </div>
  )
}
