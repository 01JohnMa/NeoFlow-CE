import { Button } from '@/components/ui/button'
import { EmptyState } from '@/components/ui/empty-state'
import { Notice } from '@/components/ui/notice'
import { getApiErrorDetail, getApiErrorHint, getApiErrorMessage, getApiErrorStatus } from '@/lib/apiError'

export function UnboundTenant() {
  return (
    <EmptyState
      title="账户还没有绑定租户"
      body="请联系管理员绑定后再使用。"
    />
  )
}

export function Forbidden() {
  return (
    <EmptyState
      title="没有权限"
      body="查看这里需要租户管理员权限。"
    />
  )
}

export function ApiAlert({ error, fallback, onRetry }: { error: unknown; fallback: string; onRetry?: () => void }) {
  if (getApiErrorStatus(error) === 403) return <Forbidden />
  const detail = getApiErrorDetail(error)
  const status = getApiErrorStatus(error)
  const code = detail?.code || (status ? String(status) : '')
  const hint = getApiErrorHint(error)
  return (
    <Notice tone="error" action={onRetry && <Button size="sm" variant="secondary" onClick={onRetry}>重试</Button>}>
      {getApiErrorMessage(error, fallback)}{code ? `（${code}）` : ''}{hint ? ` ${hint}` : ''}
    </Notice>
  )
}
