import * as React from 'react'
import { Search } from 'lucide-react'
import { cn } from '@/lib/utils'
import { CONTROL } from './control'

type InputProps = React.InputHTMLAttributes<HTMLInputElement> & {
  /** 表格里直接编辑用：平时不显示边框。 */
  bare?: boolean
}

export const Input = React.forwardRef<HTMLInputElement, InputProps>(
  ({ className, bare, ...props }, ref) => <input ref={ref} className={cn(CONTROL, 'h-9 px-3', bare && 'border-transparent bg-transparent px-2 disabled:border-transparent disabled:bg-transparent', className)} {...props} />,
)
Input.displayName = 'Input'

export const SearchInput = React.forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(
  ({ className, ...props }, ref) => (
    <span className={cn('relative block', className)}>
      <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-text-muted" aria-hidden="true" />
      <Input ref={ref} type="search" className="pl-9" {...props} />
    </span>
  ),
)
SearchInput.displayName = 'SearchInput'
