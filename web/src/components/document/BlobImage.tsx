import { useEffect, useRef, type ImgHTMLAttributes } from 'react'

/** 显示一个图片 Blob；对象地址跟着这个元素的生命周期创建和释放。 */
export function BlobImage({ blob, ...props }: { blob: Blob } & ImgHTMLAttributes<HTMLImageElement>) {
  const ref = useRef<HTMLImageElement>(null)
  useEffect(() => {
    const url = URL.createObjectURL(blob)
    if (ref.current) ref.current.src = url
    return () => URL.revokeObjectURL(url)
  }, [blob])
  return <img ref={ref} {...props} />
}
