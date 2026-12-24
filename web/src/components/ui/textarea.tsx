import * as React from 'react'
import { cn } from '@/lib/utils'
import { CONTROL } from './control'

export const Textarea = React.forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement>>(
  ({ className, ...props }, ref) => <textarea ref={ref} className={cn(CONTROL, 'block min-h-24 resize-y px-3 py-2', className)} {...props} />,
)
Textarea.displayName = 'Textarea'
