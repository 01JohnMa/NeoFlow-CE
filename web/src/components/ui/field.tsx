import { cloneElement, useId, type ReactElement, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

/** 表单项：标签、控件、说明、错误。自动把它们用 id 连起来，读屏能念出错误。 */
export function Field({ label, hint, error, required, className, children }: {
  label: ReactNode
  hint?: ReactNode
  error?: ReactNode
  required?: boolean
  className?: string
  children: ReactElement<{ id?: string; 'aria-describedby'?: string; 'aria-invalid'?: boolean }>
}) {
  const auto = useId()
  const id = children.props.id ?? auto
  const note = error || hint
  return (
    <div className={cn('space-y-1.5', className)}>
      <label htmlFor={id} className="block text-sm font-medium text-text-primary">
        {label}
        {required && <span className="ml-0.5 text-error-600" aria-hidden="true">*</span>}
      </label>
      {cloneElement(children, { id, 'aria-describedby': note ? `${id}-note` : undefined, 'aria-invalid': error ? true : undefined })}
      {note && <p id={`${id}-note`} role={error ? 'alert' : undefined} className={cn('text-xs', error ? 'text-error-600' : 'text-text-muted')}>{note}</p>}
    </div>
  )
}
