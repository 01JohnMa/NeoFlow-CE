/** 列表页的筛选和页码都放在地址里，刷新、回退、分享都能回到同一页。 */
export function readPage(params: URLSearchParams): number {
  const page = Number(params.get('page'))
  return Number.isInteger(page) && page > 1 ? page : 1
}

/** 改筛选条件即回到第 1 页；空值从地址里去掉。 */
export function withFilters(params: URLSearchParams, updates: Record<string, string | null>): URLSearchParams {
  const next = new URLSearchParams(params)
  next.delete('page')
  for (const [key, value] of Object.entries(updates)) {
    if (value) next.set(key, value)
    else next.delete(key)
  }
  return next
}

/** “近 N 日”含今天，取整到零点，同一天内查询键不变。 */
export function daysAgo(days: string | number | null, now = new Date()): string | undefined {
  const count = Number(days)
  if (!count) return undefined
  return new Date(now.getFullYear(), now.getMonth(), now.getDate() - count + 1).toISOString()
}
