import type { ReactNode } from 'react'
import { Segmented } from '@/components/ui/tabs'
import { cn } from '@/lib/utils'

export type Pane = 'source' | 'content'

/** 左原文右内容；手机上放不下两栏，用切换代替并排。 */
export function SplitView({
  pane,
  onPaneChange,
  source,
  children,
  labels = ['原文', '内容'],
  contentClassName,
}: {
  pane: Pane
  onPaneChange: (pane: Pane) => void
  source: ReactNode
  children: ReactNode
  /** 左右两栏各叫什么，手机上写在切换按钮上。 */
  labels?: [string, string]
  /** 右栏要别的宽度时给。 */
  contentClassName?: string
}) {
  return (
    <div className="flex h-full min-h-0 flex-col border-t border-border-default md:flex-row">
      <div className="px-4 py-2 md:hidden"><Segmented label={`切换${labels[0]}和${labels[1]}`} className="flex" options={[{ value: 'source', label: labels[0] }, { value: 'content', label: labels[1] }]} value={pane} onChange={onPaneChange} /></div>
      <section aria-label={labels[0]} className={cn('min-h-0 min-w-0 flex-1 flex-col md:flex', pane === 'source' ? 'flex' : 'hidden')}>{source}</section>
      <section aria-label={labels[1]} className={cn('min-h-0 w-full flex-1 flex-col border-border-default md:flex md:w-[46%] md:max-w-[680px] md:flex-none md:border-l', pane === 'content' ? 'flex' : 'hidden', contentClassName)}>{children}</section>
    </div>
  )
}
