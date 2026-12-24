import type { HTMLAttributes } from 'react'
import { cn } from '@/lib/utils'

const TONES = {
  neutral: 'bg-bg-tertiary text-text-secondary',
  accent: 'bg-primary-50 text-primary-700',
  warning: 'bg-warning-500/10 text-warning-600',
  error: 'bg-error-500/10 text-error-600',
}

export type BadgeTone = keyof typeof TONES

export function Badge({ tone = 'neutral', className, ...props }: HTMLAttributes<HTMLSpanElement> & { tone?: BadgeTone }) {
  return <span className={cn('inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 text-xs leading-5', TONES[tone], className)} {...props} />
}
