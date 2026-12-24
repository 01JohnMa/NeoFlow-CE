import * as React from 'react'
import { cn } from '@/lib/utils'

type Props = Omit<React.InputHTMLAttributes<HTMLInputElement>, 'type'> & {
  /** 不给文字时必须给 aria-label。 */
  label?: React.ReactNode
}

function choice(type: 'checkbox' | 'radio') {
  const Choice = React.forwardRef<HTMLInputElement, Props>(({ label, className, ...props }, ref) => {
    const box = <input ref={ref} type={type} className={cn('block h-4 w-4 shrink-0 cursor-pointer accent-primary-600 disabled:cursor-not-allowed', !label && className)} {...props} />
    if (!label) return box
    return <label className={cn('inline-flex min-h-9 cursor-pointer items-center gap-2 text-sm text-text-primary', className)}>{box}{label}</label>
  })
  Choice.displayName = type === 'checkbox' ? 'Checkbox' : 'Radio'
  return Choice
}

export const Checkbox = choice('checkbox')
export const Radio = choice('radio')
