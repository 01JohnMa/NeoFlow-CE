import { useMemo, useState, useSyncExternalStore } from 'react'
import { ChevronDown, ChevronUp, X } from 'lucide-react'
import { ChangeText } from '@/components/compare/ChangeText'
import { PageViewer } from '@/components/document/PageViewer'
import { AddFilesDrawer } from '@/components/playground/AddFilesDrawer'
import { Button } from '@/components/ui/button'
import { FileDrop } from '@/components/ui/file-drop'
import { Notice } from '@/components/ui/notice'
import { Spinner } from '@/components/ui/spinner'
import { Segmented } from '@/components/ui/tabs'
import type { useCompareSlots } from '@/hooks/useCompareSlots'
import { emptySideNote, firstPage, marksOn, pageLabel, SLOT_NAMES, TYPE_LABELS, type CompareResult, type Row, type SlotIndex } from '@/lib/compare'
import { ACCEPT_EXTENSIONS } from '@/lib/filePolicy'
import { cn } from '@/lib/utils'

const WIDE = '(min-width: 1280px)'

function useWide(): boolean {
  return useSyncExternalStore(
    (notify) => {
      const media = window.matchMedia(WIDE)
      media.addEventListener('change', notify)
      return () => media.removeEventListener('change', notify)
    },
    () => window.matchMedia(WIDE).matches,
  )
}

/** 一份原件，跟着选中的改动翻页、标框。换一处改动时由外面换 key，手动翻过的页随之作废。 */
function Viewer({ documentId, name, side, row, pageCount, page, onPage }: {
  documentId: string
  name: string
  side: SlotIndex
  row: Row | undefined
  pageCount: number | undefined
  page: number | undefined
  onPage: (page: number) => void
}) {
  const place = row && (side === 0 ? row.before : row.after)
  const shown = page ?? (place ? firstPage(place) : 1)
  // 标点没有框，只翻到那一页。
  const marks = useMemo(() => (place && row?.type !== 'punctuation' ? marksOn(place, shown) : undefined), [place, row?.type, shown])
  return <PageViewer documentId={documentId} fileName={name} page={shown} pageCount={pageCount} onPageChange={onPage} marks={marks} fitMarks />
}

/** 左边：原来的、新的两份。宽屏并排，窄一些时一次看一份。 */
export function CompareDocuments({ work, result, row, side, onSide, step }: {
  work: ReturnType<typeof useCompareSlots>
  result: CompareResult | undefined
  row: Row | undefined
  /** 窄屏上正在看哪一份。 */
  side: SlotIndex
  onSide: (side: SlotIndex) => void
  /** 手机上清单在另一屏，这里也能前后翻改动。 */
  step: { index: number; total: number; go: (delta: number) => void } | null
}) {
  const { slots, rejected } = work
  const [adding, setAdding] = useState<SlotIndex | null>(null)
  const [merge, setMerge] = useState(false)
  // 手动翻到的页，只对当时选中的那处改动有效。
  const [turned, setTurned] = useState<{ row?: string; pages: (number | undefined)[] }>({ pages: [] })
  const wide = useWide()
  const both = slots.every((slot) => slot?.documentId)
  const single = !wide && both
  const pages = turned.row === row?.key ? turned.pages : []

  const column = (at: SlotIndex) => {
    const slot = slots[at]
    const name = SLOT_NAMES[at]
    const note = slot && row ? emptySideNote(row, at) : null
    return (
      <div key={at} className={cn('flex min-h-0 min-w-0 flex-col', (wide || single || !slot) && 'flex-1')}>
        <div className="flex h-10 shrink-0 items-center gap-2 px-3">
          <h2 className="shrink-0 text-sm font-semibold">{name}</h2>
          <span className="min-w-0 flex-1 truncate text-sm text-text-secondary" title={slot?.name}>{slot?.name}</span>
          {slot && (
            <>
              <Button variant="link" className="shrink-0" onClick={() => setAdding(at)}>更换</Button>
              <Button variant="ghost" size="icon-sm" aria-label={`移除${name}那份`} onClick={() => work.clear(at)}><X className="h-3.5 w-3.5" /></Button>
            </>
          )}
        </div>
        {!slot ? (
          <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 px-3 pb-3">
            <FileDrop className="max-h-96 min-h-24 flex-1" accept={ACCEPT_EXTENSIONS} label={`选择${name}那份，或拖到这里`} hint={at === 0 ? '两份一起拖进来，按顺序放好' : undefined} onFiles={(files) => void work.upload(files, at, false)} />
            <Button variant="link" onClick={() => setAdding(at)}>从已有文档里选</Button>
          </div>
        ) : slot.status === 'uploading' ? (
          <p role="status" className={cn('flex items-center justify-center gap-2 bg-bg-tertiary py-6 text-sm text-text-muted', (wide || single) && 'flex-1')}><Spinner />上传中</p>
        ) : slot.status === 'failed' ? (
          <div className="flex-1 px-3"><Notice tone="error">{slot.error}</Notice></div>
        ) : (wide || single) && (
          <div className="min-h-0 flex-1">
            <Viewer
              key={`${slot.documentId}:${row?.key}`}
              documentId={slot.documentId!}
              name={slot.name}
              side={at}
              row={row}
              pageCount={result?.documents.find((item) => item.document_id === slot.documentId)?.page_count}
              page={pages[at]}
              onPage={(page) => {
                const next = [...pages]
                next[at] = page
                setTurned({ row: row?.key, pages: next })
              }}
            />
          </div>
        )}
        {/* 放在原件下面，两份的翻页栏和页面顶端才对得齐 */}
        {note && <p className="shrink-0 truncate border-t border-border-default px-3 py-1.5 text-xs text-text-secondary" title={note}>{note}</p>}
      </div>
    )
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {rejected.length > 0 && <div className="px-3 pt-2"><Notice tone="error">{rejected.map((line, at) => <p key={at} className="break-all">{line}</p>)}</Notice></div>}
      {single && (
        <div className="px-3 pt-2">
          <Segmented label="看哪一份" className="flex" options={[{ value: '0', label: SLOT_NAMES[0] }, { value: '1', label: SLOT_NAMES[1] }]} value={side === 0 ? '0' : '1'} onChange={(value) => onSide(value === '0' ? 0 : 1)} />
        </div>
      )}
      <div className={cn('flex min-h-0 flex-1 divide-border-default', wide ? 'divide-x' : 'flex-col')}>
        {single ? column(side) : [column(0), column(1)]}
      </div>
      {step && row && (
        <div className="border-t border-border-default px-3 py-2 md:hidden">
          <div className="flex items-center gap-2 text-xs">
            <span className="font-semibold">{TYPE_LABELS[row.type]}</span>
            <span className="min-w-0 flex-1 truncate tabular-nums text-text-muted">{pageLabel(row)}</span>
            <span className="tabular-nums text-text-secondary">{step.index + 1} / {step.total}</span>
            <Button variant="secondary" size="icon-sm" aria-label="上一处改动" disabled={step.index <= 0} onClick={() => step.go(-1)}><ChevronUp className="h-4 w-4" /></Button>
            <Button variant="secondary" size="icon-sm" aria-label="下一处改动" disabled={step.index >= step.total - 1} onClick={() => step.go(1)}><ChevronDown className="h-4 w-4" /></Button>
          </div>
          <p className="mt-1 line-clamp-3 whitespace-pre-wrap break-words text-sm"><ChangeText row={row} /></p>
        </div>
      )}
      {adding !== null && (
        <AddFilesDrawer
          presentIds={new Set(slots.flatMap((slot) => slot?.documentId ?? []))}
          merge={merge}
          onMergeChange={setMerge}
          onFiles={(files) => void work.upload(files, adding, merge)}
          onAdd={(documents) => work.addDocuments(documents, adding)}
          onClose={() => setAdding(null)}
        />
      )}
    </div>
  )
}
