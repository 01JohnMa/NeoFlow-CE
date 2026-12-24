import { useEffect, useRef } from 'react'
import { Download } from 'lucide-react'
import { ChangeText } from '@/components/compare/ChangeText'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Notice } from '@/components/ui/notice'
import { Segmented } from '@/components/ui/tabs'
import {
  compareTableRows, filterOptions, headline, nextIndex, pageLabel, TYPE_LABELS, type CompareFilter, type CompareResult, type Row,
} from '@/lib/compare'
import { downloadText, toCsv } from '@/lib/resultExport'
import { unreadNotice } from '@/lib/review'
import { cn } from '@/lib/utils'

/** 结论在上，下面是改动清单；清单自己滚动，标题和筛选一直看得见。 */
export function CompareResultView({ result, rows, filter, onFilter, selected, onSelect }: {
  result: CompareResult
  /** 筛选之后要列的行。 */
  rows: Row[]
  filter: CompareFilter
  onFilter: (filter: CompareFilter) => void
  selected: Row | undefined
  /** clicked：手机上点了一行要切到原件那边。 */
  onSelect: (row: Row, clicked: boolean) => void
}) {
  const list = useRef<HTMLUListElement>(null)
  const options = filterOptions(result)
  const unread = unreadNotice(result.documents)
  const index = rows.findIndex((row) => row.key === selected?.key)

  const rowButton = (at: number) => list.current?.querySelectorAll<HTMLElement>('button')[at]

  // 结果刚出来时把焦点给第一处，直接按方向键就能往下看；正在别处操作就不抢。
  useEffect(() => {
    if (document.activeElement === document.body) list.current?.querySelector<HTMLElement>('button')?.focus({ preventScroll: true })
  }, [])

  useEffect(() => {
    list.current?.querySelector('[aria-current]')?.scrollIntoView({ block: 'nearest' })
  }, [selected?.key])

  return (
    <section className="flex min-h-0 flex-1 flex-col text-sm">
      <div className="space-y-3 px-5 pb-3 pt-4">
        <div className="flex items-start justify-between gap-2">
          <h2 className="text-base font-semibold text-text-primary">{headline(result)}</h2>
          {options.length > 0 && (
            <Button variant="ghost" size="sm" className="-mr-3 -mt-1" onClick={() => downloadText('比对结果.csv', toCsv(compareTableRows(result)), 'text/csv')}>
              <Download className="h-4 w-4" />导出表格
            </Button>
          )}
        </div>
        {unread && <Notice tone="warning">{unread}</Notice>}
        {result.changes.some((change) => change.scanned) && <Notice tone="warning">标“扫描件”的改动可能是识别误差，请看原图。</Notice>}
        {options.length > 1 && <Segmented label="看哪些改动" className="max-w-full overflow-x-auto [&>button]:px-1.5" options={options} value={filter} onChange={onFilter} />}
      </div>
      <ul
        ref={list}
        aria-label="改动清单，用上下方向键逐处看"
        className="min-h-0 flex-1 divide-y divide-border-default overflow-auto border-t border-border-default"
        onKeyDown={(event) => {
          const next = nextIndex(event.key, index, rows.length)
          if (next === null) return
          event.preventDefault()
          onSelect(rows[next], false)
          rowButton(next)?.focus({ preventScroll: true })
        }}
      >
        {rows.map((row, at) => {
          const current = at === index
          return (
            <li key={row.key}>
              <Button
                variant="ghost"
                aria-current={current || undefined}
                // Tab 键只停在选中的那一行，行与行之间用方向键
                tabIndex={current || (index < 0 && at === 0) ? 0 : -1}
                className={cn(
                  'block h-auto w-full whitespace-normal rounded-none border-l-2 py-2.5 pl-[18px] pr-5 text-left font-normal text-text-primary hover:text-text-primary focus-visible:-outline-offset-2',
                  current ? 'border-primary-600 bg-primary-50 hover:bg-primary-50' : 'border-transparent',
                )}
                onClick={() => onSelect(row, true)}
              >
                <span className="flex flex-wrap items-center gap-x-2 text-xs">
                  <span className="font-semibold text-text-primary">{TYPE_LABELS[row.type]}</span>
                  <span className="tabular-nums text-text-muted">{pageLabel(row)}</span>
                  {row.has_number && <Badge>数字</Badge>}
                  {row.scanned && <Badge tone="warning">扫描件</Badge>}
                </span>
                {/* 长的先收成 4 行，选中后全部展开 */}
                <span className={cn('mt-1 whitespace-pre-wrap break-words [tab-size:4]', current ? 'block' : 'line-clamp-4')}>
                  <ChangeText row={row} />
                </span>
              </Button>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
