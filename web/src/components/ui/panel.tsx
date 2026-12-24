import type { HTMLAttributes, ReactNode } from 'react'
import { cn } from '@/lib/utils'

/** 一块独立的内容。不要套娃：面板里再分组用标题和间距，不再加框。 */
export function Panel({ title, action, className, children, ...props }: Omit<HTMLAttributes<HTMLElement>, 'title'> & { title?: ReactNode; action?: ReactNode }) {
  return (
    <section className={cn('rounded-lg bg-bg-secondary p-5', className)} {...props}>
      {title && <SectionTitle action={action} className="mb-3">{title}</SectionTitle>}
      {children}
    </section>
  )
}

export function SectionTitle({ action, className, children }: { action?: ReactNode; className?: string; children: ReactNode }) {
  return (
    <div className={cn('flex min-h-8 items-center justify-between gap-3', className)}>
      <h2 className="text-base font-semibold text-text-primary">{children}</h2>
      {action}
    </div>
  )
}
