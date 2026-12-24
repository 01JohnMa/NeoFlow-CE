import type { ReactNode } from 'react'
import { Dialog as Base } from '@base-ui/react/dialog'
import { X } from 'lucide-react'
import { cn } from '@/lib/utils'
import { Button } from './button'

/** 弹窗（center）与抽屉（right）。由父组件决定渲不渲染；footer 放操作按钮，内容再长也看得见。
 * closeOn：anywhere 点外面也关；button 只认 Esc、关闭和取消，用于填了内容怕丢的表单；never 只能由内容里的按钮关，用于只显示一次的密钥。 */
export function Dialog({ title, onClose, side = 'center', size = 'md', closeOn = 'anywhere', footer, children }: {
  title: string
  onClose: () => void
  side?: 'center' | 'right'
  size?: 'md' | 'lg'
  closeOn?: 'anywhere' | 'button' | 'never'
  footer?: ReactNode
  children?: ReactNode
}) {
  return (
    <Base.Root open disablePointerDismissal={closeOn !== 'anywhere'} onOpenChange={(open) => { if (!open && closeOn !== 'never') onClose() }}>
      <Base.Portal>
        <Base.Backdrop className="fixed inset-0 z-40 bg-black/40" />
        <Base.Viewport className={cn('fixed inset-0 z-40 flex', side === 'right' ? 'justify-end' : 'items-center justify-center p-4')}>
          <Base.Popup className={cn(
            'relative flex w-full flex-col bg-bg-primary text-text-primary shadow-xl outline-none',
            side === 'right' ? 'h-full' : 'max-h-full rounded-lg',
            size === 'lg' ? 'max-w-3xl' : side === 'right' ? 'max-w-lg' : 'max-w-md',
          )}>
            <Base.Title className="min-w-0 break-words pb-2 pl-5 pr-14 pt-5 text-base font-semibold">{title}</Base.Title>
            <div className="min-h-0 flex-1 overflow-auto px-5 pb-5 pt-1">{children}</div>
            {footer && <div className="flex justify-end gap-2 border-t border-border-default px-5 py-3">{footer}</div>}
            {/* 放在最后：打开时焦点先落到内容里的第一个控件，而不是关闭按钮 */}
            {closeOn !== 'never' && <Base.Close render={<Button variant="ghost" size="icon-sm" className="absolute right-3 top-4" aria-label="关闭" />}><X className="h-4 w-4" /></Base.Close>}
          </Base.Popup>
        </Base.Viewport>
      </Base.Portal>
    </Base.Root>
  )
}
