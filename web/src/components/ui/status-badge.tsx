import { CircleAlert, Loader2 } from 'lucide-react'
import { getStatusText } from '@/lib/utils'
import { Badge } from './badge'

/** 只让需要注意的状态显眼：完成是常态，用普通文字；进行中带转圈；失败用红色。 */
export function StatusBadge({ status, title }: { status?: string | null; title?: string }) {
  if (status === 'failed') return <Badge tone="error" title={title}><CircleAlert className="h-3 w-3" aria-hidden="true" />失败</Badge>
  if (status === 'processing' || status === 'queued') {
    return <Badge tone="accent" title={title}><Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />{getStatusText(status)}</Badge>
  }
  return <span className="whitespace-nowrap text-sm text-text-secondary" title={title}>{getStatusText(status)}</span>
}
