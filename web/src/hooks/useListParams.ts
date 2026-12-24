import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { readPage, withFilters } from '@/lib/listParams'

export function useListParams() {
  const [params, setParams] = useSearchParams()
  const setFilters = useCallback((updates: Record<string, string | null>) => {
    setParams((current) => withFilters(current, updates), { replace: true })
  }, [setParams])
  const setPage = useCallback((page: number) => {
    setParams((current) => {
      const next = new URLSearchParams(current)
      if (page > 1) next.set('page', String(page))
      else next.delete('page')
      return next
    })
  }, [setParams])
  return { params, setParams, setFilters, setPage, page: readPage(params) }
}

/** 搜索框：输入即时显示，停顿 300ms 后才写进地址。 */
export function useSearchText(value: string, commit: (value: string) => void) {
  const [text, setText] = useState(value)
  const [seen, setSeen] = useState(value)
  // 地址被别处改了（清除筛选、回退），输入框跟着走。
  if (seen !== value) {
    setSeen(value)
    if (value !== text.trim()) setText(value)
  }
  useEffect(() => {
    if (text.trim() === value) return
    const timer = window.setTimeout(() => commit(text.trim()), 300)
    return () => window.clearTimeout(timer)
  }, [text, value, commit])
  return [text, setText] as const
}
