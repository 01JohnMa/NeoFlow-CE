import { Link } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { CONFIDENCE_LABELS, pagesText, type Segment } from '@/lib/sorting'
import { cn } from '@/lib/utils'
import type { SplitDocument } from '@/services/sorting'
import { PageThumbnail } from './PageThumbnail'

/** 拆出来的各段：点一段翻到它的第一页，勾选决定哪些存成文档；存过的给出文档链接。 */
export function SegmentList({ documentId, segments, currentPage, onShowPage, checked, onToggle, saved }: {
  documentId: string
  segments: Segment[]
  /** 左边正在看的页，它所在的段标为当前。 */
  currentPage?: number
  onShowPage?: (page: number) => void
  /** 不给就没有勾选框。 */
  checked?: ReadonlySet<number>
  onToggle: (index: number) => void
  saved?: SplitDocument[]
}) {
  return (
    <ul className="divide-y divide-border-default">
      {segments.map((segment, index) => {
        const current = currentPage !== undefined && currentPage >= segment.start_page && currentPage <= segment.end_page
        const name = segment.category ?? '未归类'
        const pages = pagesText(segment.start_page, segment.end_page)
        const document = saved?.find((item) => item.segment === index)
        return (
          <li key={segment.start_page} className={cn('flex items-center gap-3 py-2', current && 'bg-primary-50')}>
            {checked && <Checkbox aria-label={`选择 ${name}（${pages}）`} checked={checked.has(index)} onChange={() => onToggle(index)} />}
            <Button variant="ghost" className="h-auto min-w-0 flex-1 justify-start gap-3 whitespace-normal px-1 py-0 text-left font-normal text-text-primary hover:bg-transparent" aria-current={current || undefined} onClick={() => onShowPage?.(segment.start_page)}>
              <PageThumbnail documentId={documentId} page={segment.start_page} />
              <span className="min-w-0">
                <span className="block break-words font-medium">{name}</span>
                <span className="block text-text-secondary">{pages}{segment.confidence !== 'high' && `，把握${CONFIDENCE_LABELS[segment.confidence]}`}</span>
              </span>
            </Button>
            {document && <Link to={`/documents/${document.document_id}`} title={document.display_name} className="shrink-0 px-2 text-primary-700 hover:underline">打开文档</Link>}
          </li>
        )
      })}
    </ul>
  )
}
