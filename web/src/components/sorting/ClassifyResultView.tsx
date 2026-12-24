import { PageChip } from '@/components/ui/evidence'
import { CONFIDENCE_LABELS, type ClassifyResult } from '@/lib/sorting'

export function ClassifyResultView({ result, onShowPage }: {
  result: ClassifyResult
  /** 点依据页时在原件上翻过去。 */
  onShowPage?: (page: number) => void
}) {
  return (
    <section className="space-y-3 text-sm">
      <div>
        <p className="text-lg font-semibold text-text-primary">{result.category ?? '没有对得上的类别'}</p>
        <p className="text-text-secondary">把握：{CONFIDENCE_LABELS[result.confidence]}</p>
      </div>
      <p className="whitespace-pre-wrap break-words">{result.reason}</p>
      {result.source_pages.length > 0 && (
        <p className="flex flex-wrap items-center gap-1">
          <span className="mr-1 text-text-secondary">依据页</span>
          {result.source_pages.map((page) => <PageChip key={page} page={page} of="分类依据" onClick={onShowPage && (() => onShowPage(page))} />)}
        </p>
      )}
      {result.pages_read < result.page_count && <p className="text-text-muted">读了前 {result.pages_read} 页，共 {result.page_count} 页</p>}
    </section>
  )
}
