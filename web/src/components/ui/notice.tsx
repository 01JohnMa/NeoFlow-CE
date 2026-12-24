import type { ReactNode } from 'react'
import { AlertTriangle, CircleAlert, Info } from 'lucide-react'
import { cn } from '@/lib/utils'

const TONES = {
  info: { icon: Info, className: 'bg-bg-tertiary text-text-primary', iconClass: 'text-text-secondary' },
  warning: { icon: AlertTriangle, className: 'bg-warning-500/10 text-text-primary', iconClass: 'text-warning-600' },
  error: { icon: CircleAlert, className: 'bg-error-500/10 text-text-primary', iconClass: 'text-error-600' },
}

/** 页面内的提示。说清发生了什么、接下来怎么办；error 会被读屏立刻念出。 */
export function Notice({ tone = 'info', action, className, children }: { tone?: keyof typeof TONES; action?: ReactNode; className?: string; children: ReactNode }) {
  const { icon: Icon, className: toneClass, iconClass } = TONES[tone]
  return (
    <div role={tone === 'error' ? 'alert' : 'status'} className={cn('flex items-start gap-2.5 rounded px-3 py-2 text-sm', toneClass, className)}>
      <Icon className={cn('mt-[3px] h-4 w-4 shrink-0', iconClass)} aria-hidden="true" />
      <div className="min-w-0 flex-1 break-words">{children}</div>
      {action}
    </div>
  )
}
