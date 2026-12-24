/* eslint-disable react-refresh/only-export-components */
import * as React from 'react'
import { cva, type VariantProps } from 'class-variance-authority'
import { Loader2 } from 'lucide-react'
import { cn } from '@/lib/utils'

const buttonVariants = cva(
  'inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded text-sm font-medium transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-600 disabled:pointer-events-none',
  {
    variants: {
      variant: {
        /** 每个页面只有一个主操作。 */
        default: 'bg-primary-600 text-white hover:bg-[#186232] active:bg-primary-800 disabled:bg-bg-tertiary disabled:text-text-muted',
        secondary: 'border border-border-strong bg-bg-card text-text-primary hover:bg-bg-hover disabled:border-border-default disabled:text-text-muted',
        ghost: 'text-text-secondary hover:bg-bg-hover hover:text-text-primary disabled:text-text-muted',
        /** 只放在确认框里；列表和页头的删除用菜单项。 */
        destructive: 'bg-error-500 text-white hover:bg-[#A82B22] disabled:bg-bg-tertiary disabled:text-text-muted',
        /** 行内的次要动作，跟着文字走，没有高度。 */
        link: 'text-primary-700 underline-offset-4 hover:underline disabled:text-text-muted',
      },
      size: {
        default: 'h-9 px-4',
        sm: 'h-8 px-3',
        icon: 'h-9 w-9',
        'icon-sm': 'h-8 w-8',
      },
    },
    compoundVariants: [{ variant: 'link', className: 'h-auto px-0' }],
    defaultVariants: { variant: 'default', size: 'default' },
  },
)

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement>, VariantProps<typeof buttonVariants> {
  loading?: boolean
}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, loading, disabled, type = 'button', children, ...props }, ref) => (
    <button ref={ref} type={type} className={cn(buttonVariants({ variant, size }), className)} disabled={disabled || loading} {...props}>
      {loading && <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />}
      {children}
    </button>
  ),
)
Button.displayName = 'Button'

/** 长得像按钮的链接：<Link className={buttonClass()}>。不要把 Button 套在 Link 里，键盘会停两次。 */
export const buttonClass = (options?: VariantProps<typeof buttonVariants>) => buttonVariants(options)
