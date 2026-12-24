import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { BlobImage } from '@/components/document/BlobImage'
import { documentsService } from '@/services/documents'

const WIDTH = 240

/** 某一页的缩略图，滚到跟前才取；没有页面图的格式留一块空白。 */
export function PageThumbnail({ documentId, page }: { documentId: string; page: number }) {
  const ref = useRef<HTMLSpanElement>(null)
  const [near, setNear] = useState(false)

  useEffect(() => {
    if (!ref.current) return
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return
      setNear(true)
      observer.disconnect()
    })
    observer.observe(ref.current)
    return () => observer.disconnect()
  }, [])

  const image = useQuery({
    queryKey: ['page-thumbnail', documentId, page],
    queryFn: ({ signal }) => documentsService.fetchPageImage(documentId, page, signal, WIDTH),
    enabled: near,
    retry: false,
    staleTime: Infinity,
  })

  return (
    <span ref={ref} className="flex h-20 w-14 shrink-0 items-start overflow-hidden rounded-sm border border-border-default bg-bg-tertiary">
      {image.data && <BlobImage blob={image.data.blob} alt="" className="w-full bg-white" />}
    </span>
  )
}
