import { useState } from 'react'
import { Link } from 'react-router-dom'
import { skipToken, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, buttonClass } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Notice } from '@/components/ui/notice'
import { documentKeys } from '@/hooks/useDocuments'
import { describeApiError } from '@/lib/apiError'
import type { SplitResult } from '@/lib/sorting'
import { sortingService, type SplitDocument } from '@/services/sorting'
import { SegmentList } from './SegmentList'

export function SplitResultView({ jobId, documentId, result, savable, currentPage, onShowPage }: {
  jobId: string
  documentId: string
  result: SplitResult
  /** 原件不是 PDF 时不能按页存成文档。 */
  savable: boolean
  currentPage?: number
  onShowPage?: (page: number) => void
}) {
  const [unchecked, setUnchecked] = useState<ReadonlySet<number>>(new Set())
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const queryClient = useQueryClient()
  // 存过的结果放在缓存里：切走页签再回来还在，不会重复存一遍。
  const key = ['split-documents', jobId]
  const created = useQuery<SplitDocument[] | null>({ queryKey: key, queryFn: skipToken, gcTime: Infinity }).data
  const indexes = result.segments.map((_, index) => index)
  const checked = new Set(indexes.filter((index) => !unchecked.has(index)))

  const savedQuery = created?.map((item) => `doc=${item.document_id}`).join('&')

  const toggle = (index: number) => setUnchecked((current) => {
    const next = new Set(current)
    if (!next.delete(index)) next.add(index)
    return next
  })

  const save = async () => {
    setError('')
    setSaving(true)
    try {
      const documents = await sortingService.splitDocuments(jobId, unchecked.size ? [...checked] : null)
      queryClient.setQueryData(key, documents)
      void queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
    } catch (cause) {
      setError(describeApiError(cause, '存成文档失败，请稍后重试'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="space-y-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          {savable && !created && result.segments.length > 1 && (
            <Checkbox aria-label="全选" checked={!unchecked.size} onChange={() => setUnchecked(unchecked.size ? new Set() : new Set(indexes))} />
          )}
          <p className="text-text-secondary">{created ? `已存成 ${created.length} 份文档` : `共 ${result.page_count} 页，分成 ${result.segments.length} 段`}</p>
        </div>
        {created ? (
          <div className="flex flex-wrap items-center gap-3">
            <Button variant="link" onClick={() => queryClient.setQueryData(key, null)}>重新挑选</Button>
            <Link to={`/extract?${savedQuery}`} className={buttonClass({ variant: 'secondary' })}>去抽取</Link>
            <Link to={`/review?${savedQuery}`} className={buttonClass({ variant: 'secondary' })}>去审核</Link>
          </div>
        ) : result.segments.length > 0 && !savable ? (
          <p className="text-text-muted">原件不是 PDF，不能按页存成单独的文档</p>
        ) : result.segments.length > 0 && (
          <Button loading={saving} disabled={!checked.size} onClick={() => void save()}>{checked.size ? `存成 ${checked.size} 份文档` : '先勾选要存的段'}</Button>
        )}
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      <SegmentList
        documentId={documentId}
        segments={result.segments}
        currentPage={currentPage}
        onShowPage={onShowPage}
        checked={savable && !created ? checked : undefined}
        onToggle={toggle}
        saved={created ?? undefined}
      />
      {result.omitted_pages.length > 0 && <p className="text-text-muted">对不上任何类别、没有列出的页：第 {result.omitted_pages.join('、')} 页</p>}
    </section>
  )
}
