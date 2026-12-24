import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronLeft, ChevronRight, ZoomIn, ZoomOut } from 'lucide-react'
import { documentsService } from '@/services/documents'
import { extractService, type SourceFocus } from '@/services/extract'
import { getApiErrorStatus } from '@/lib/apiError'
import { bboxToOverlayRect, getBlockTypeLabel } from '@/lib/parseViewer'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Notice } from '@/components/ui/notice'
import { Spinner } from '@/components/ui/spinner'
import { BlobImage } from './BlobImage'
import type { ParsePage } from '@/types'

interface PageViewerProps {
  documentId: string
  fileName: string
  page: number
  onPageChange: (page: number) => void
  /** 页面图取不到时（如 Word）用的页数；取到了以原件总页数为准。 */
  pageCount?: number | null
  /** 当前页的解析结果，给了就在页面图上画出版面块。 */
  parsePage?: ParsePage | null
  selectedBlockId?: string | null
  onSelectBlock?: (blockId: string) => void
  /** 正在核对的字段：在它的来源页上用荧光笔标出依据，并滚到那里。 */
  evidence?: SourceFocus | null
  /** 直接给当前页要标的框（页面比例 [x0, y0, x1, y1]）；给了空数组表示依据在这页但标不出位置。 */
  marks?: number[][]
  /** 两份并排时每份很窄：有标框时放大一点、裁掉页边，并挪到标框那里。标框可能只圈住一个数字，四周多留一点。手动缩放过就不再自动放大。 */
  fitMarks?: boolean
  actions?: ReactNode
}

function failureText(status: number | undefined): string {
  if (status === 409) return '这种格式没有页面图像，解析内容仍可查看。'
  if (status === 404) return '没有这一页，或原件已经不在。'
  return '页面图像加载失败。'
}

export function PageViewer({
  documentId, fileName, page, onPageChange, pageCount: parsedPageCount, parsePage, selectedBlockId, onSelectBlock, evidence, marks: given, fitMarks, actions,
}: PageViewerProps) {
  const [zoom, setZoom] = useState<number | null>(null)
  // 放大到 1.2 倍仍能看到页面中间八成多，正文整行不被切掉
  const scale = zoom ?? (fitMarks && given?.length ? 1.2 : 1)
  const scrollerRef = useRef<HTMLDivElement>(null)
  const selectedRef = useRef<HTMLButtonElement>(null)
  const markRef = useRef<HTMLSpanElement>(null)
  const image = useQuery({
    queryKey: ['page-image', documentId, page],
    // 翻页或离开时用 signal 取消还没回来的请求。
    queryFn: ({ signal }) => documentsService.fetchPageImage(documentId, page, signal),
    retry: false,
    staleTime: Infinity,
    gcTime: 60_000,
  })
  // 记住页数，翻页加载中不闪；换文档就作废
  const [source, setSource] = useState({ documentId, pageCount: null as number | null })
  const fetched = image.data?.pageCount ?? null
  if (source.documentId !== documentId || (fetched && fetched !== source.pageCount)) setSource({ documentId, pageCount: fetched })
  const pageCount = source.pageCount ?? parsedPageCount
  const grounding = useQuery({
    queryKey: ['extract-grounding', evidence?.jobId],
    queryFn: () => extractService.getJobGrounding(evidence!.jobId),
    enabled: !!evidence,
    retry: false,
    staleTime: 60_000,
  })
  const located = grounding.data?.grounding.status === 'available' ? grounding.data.grounding : null
  const onSourcePage = !!evidence && evidence.page === page
  const boxes = given ?? (onSourcePage
    ? (located?.fields[evidence.path]?.supports ?? []).flatMap((ref) => (ref.page_no === page ? [ref.bbox] : []))
    : [])
  const marks = boxes.flatMap((box) => {
    const rect = bboxToOverlayRect(box, { width: 1, height: 1 })
    return rect ? [rect] : []
  })
  const status = image.isError ? getApiErrorStatus(image.error) : undefined
  const blocks = parsePage && parsePage.page_no === page ? parsePage.blocks : []

  useEffect(() => {
    selectedRef.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }, [selectedBlockId, image.data])

  // 函数体要带花括号：新浏览器里 scrollIntoView 返回 Promise，不能当成 effect 的清理函数返回
  const showMark = () => {
    const scroller = scrollerRef.current
    // 先左右居中，标框还在外面（页边上的字）再由下面的 nearest 挪过去
    if (fitMarks && scroller) scroller.scrollLeft = (scroller.scrollWidth - scroller.clientWidth) / 2
    markRef.current?.scrollIntoView({ block: 'center', inline: 'nearest' })
  }
  useEffect(showMark, [evidence, given, page, image.data, grounding.data, scale, fitMarks])

  return (
    <div className="flex h-full min-h-0 flex-col bg-bg-tertiary">
      <div className="flex items-center gap-0.5 bg-bg-primary px-3 py-2 text-text-secondary">
        <Button variant="ghost" size="icon-sm" aria-label="上一页" disabled={page <= 1} onClick={() => onPageChange(page - 1)}>
          <ChevronLeft className="h-4 w-4" />
        </Button>
        <span className="min-w-[56px] text-center text-sm tabular-nums" aria-live="polite">
          {page}{pageCount ? ` / ${pageCount}` : ''}
        </span>
        <Button variant="ghost" size="icon-sm" aria-label="下一页" disabled={pageCount ? page >= pageCount : image.isError} onClick={() => onPageChange(page + 1)}>
          <ChevronRight className="h-4 w-4" />
        </Button>
        <span className="mx-1 h-4 w-px bg-border-default" />
        <Button variant="ghost" size="icon-sm" aria-label="缩小" disabled={scale <= 0.5} onClick={() => setZoom(Math.max(0.5, scale - 0.25))}>
          <ZoomOut className="h-4 w-4" />
        </Button>
        <span className="min-w-[40px] text-center text-sm tabular-nums">{Math.round(scale * 100)}%</span>
        <Button variant="ghost" size="icon-sm" aria-label="放大" disabled={scale >= 3} onClick={() => setZoom(Math.min(3, scale + 0.25))}>
          <ZoomIn className="h-4 w-4" />
        </Button>
        {actions}
      </div>

      <div ref={scrollerRef} className="min-h-0 flex-1 overflow-auto p-4">
        {image.isLoading && (
          <div className="mx-auto flex aspect-[3/4] max-h-full w-full max-w-xl items-center justify-center bg-bg-card">
            <Spinner />
          </div>
        )}
        {(given || (onSourcePage && !grounding.isLoading)) && image.data && marks.length === 0 && (
          <Notice className="mb-3">依据在这一页，但标不出具体位置。</Notice>
        )}
        {image.isError && (
          <div role="status" className="flex flex-col items-center gap-3 px-4 py-12 text-center text-sm text-text-muted">
            <p>{failureText(status)}</p>
            {status !== 404 && status !== 409 && <Button size="sm" variant="secondary" onClick={() => void image.refetch()}>重试</Button>}
          </div>
        )}
        {image.data && (
          <div className="relative mx-auto" style={{ width: `${scale * 100}%` }}>
            <BlobImage
              key={`${documentId}:${page}`}
              blob={image.data.blob}
              alt={`${fileName} 第 ${page} 页`}
              draggable={false}
              // 图排好版之后标框才有位置可滚
              onLoad={showMark}
              className="block h-auto w-full select-none bg-white shadow-sm"
            />
            {marks.map((rect, index) => (
              <span
                key={index}
                ref={index === 0 ? markRef : undefined}
                aria-hidden="true"
                className="nf-mark absolute"
                style={fitMarks
                  ? { left: `calc(${rect.left}% - 3px)`, top: `calc(${rect.top}% - 2px)`, width: `calc(${rect.width}% + 6px)`, height: `calc(${rect.height}% + 4px)` }
                  : { left: `${rect.left}%`, top: `${rect.top}%`, width: `${rect.width}%`, height: `${rect.height}%` }}
              />
            ))}
            {!evidence && blocks.map((block) => {
              const rect = bboxToOverlayRect(block.bbox, parsePage!)
              if (!rect) return null
              const selected = block.id === selectedBlockId
              return (
                // 盖在页面图上的热区，位置和大小跟着版面块走，不是普通按钮
                // eslint-disable-next-line no-restricted-syntax
                <button
                  key={block.id}
                  ref={selected ? selectedRef : undefined}
                  type="button"
                  aria-label={`${getBlockTypeLabel(block.type)}：${(block.text || '').slice(0, 30)}`}
                  aria-pressed={selected}
                  onClick={() => onSelectBlock?.(block.id)}
                  className={cn(
                    'absolute rounded-sm border',
                    selected ? 'z-10 border-2 border-primary-600 bg-primary-500/25' : 'border-primary-500/40 hover:bg-primary-500/15',
                  )}
                  style={{ left: `${rect.left}%`, top: `${rect.top}%`, width: `${rect.width}%`, height: `${rect.height}%` }}
                />
              )
            })}
          </div>
        )}
      </div>
    </div>
  )
}
