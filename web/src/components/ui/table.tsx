import type { HTMLAttributes, TdHTMLAttributes, ThHTMLAttributes } from 'react'
import { cn } from '@/lib/utils'

/** 列表表格。横向放不下时只在表格里滚动，页面不动；stale 表示正在取新数据，先淡显旧行；fill 用于又宽又长的表，两个方向都在表格里滚。
 * 行的底色左右各多出 8px，文字仍和标题对齐；自己管内边距的表用 plain 关掉。 */
export function Table({ stale, fill, plain, className, children, ...props }: HTMLAttributes<HTMLTableElement> & { stale?: boolean; fill?: boolean; plain?: boolean }) {
  return (
    <div className={cn(fill ? 'min-h-0 overflow-auto' : 'overflow-x-auto', !fill && !plain && '-mx-2', stale && 'opacity-60')}>
      <table className={cn('w-full text-left text-sm', className)} {...props}>{children}</table>
    </div>
  )
}

export function THead({ children }: { children: React.ReactNode }) {
  return <thead className="border-b border-border-default text-xs text-text-muted"><tr>{children}</tr></thead>
}

export function TH({ className, ...props }: ThHTMLAttributes<HTMLTableCellElement>) {
  return <th scope="col" className={cn('h-9 whitespace-nowrap px-3 font-normal first:pl-2 last:pr-2', className)} {...props} />
}

export function TR({ className, selected, ...props }: HTMLAttributes<HTMLTableRowElement> & { selected?: boolean }) {
  return <tr aria-selected={selected} className={cn('group border-b border-border-default hover:bg-bg-hover', selected && 'bg-primary-50', className)} {...props} />
}

/** main 是这一行的名字：桌面上占一半宽、手机上占满，过长截断；别的列再多也至少留 160px，放不下就整张表横向滚动。muted 是时间、模板这类次要信息。 */
export function TD({ main, muted, className, ...props }: TdHTMLAttributes<HTMLTableCellElement> & { main?: boolean; muted?: boolean }) {
  return <td className={cn('h-12 px-3 first:pl-2 last:pr-2', main ? 'w-full min-w-40 max-w-0 font-medium md:w-1/2' : 'whitespace-nowrap', muted && 'text-text-secondary', className)} {...props} />
}
