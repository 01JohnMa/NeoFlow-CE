import { Check } from 'lucide-react'
import { cn } from '@/lib/utils'

/** 有先后的几步，标出走到哪一步。只用在真有顺序的流程里。 */
export function Steps({ label, steps, current, className }: { label: string; steps: readonly string[]; current: number; className?: string }) {
  return (
    <ol aria-label={label} className={cn('flex flex-wrap items-center gap-x-3 gap-y-1 text-sm', className)}>
      {steps.map((step, index) => (
        <li key={step} aria-current={index === current ? 'step' : undefined} className={cn('flex items-center gap-1.5', index === current ? 'font-medium text-text-primary' : 'text-text-muted')}>
          {index > 0 && <span aria-hidden="true" className="mr-1.5 h-px w-6 bg-border-strong" />}
          {index < current && <Check className="h-4 w-4 text-primary-700" aria-label="已完成" />}
          {step}
        </li>
      ))}
    </ol>
  )
}
