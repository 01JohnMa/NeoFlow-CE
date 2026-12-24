import type { ReactNode } from 'react'
import { Menu as Base } from '@base-ui/react/menu'
import { Link } from 'react-router-dom'
import { cn } from '@/lib/utils'
import { Button, type ButtonProps } from './button'
import { POPUP, POPUP_ITEM } from './popup'

export interface MenuItem {
  label: string
  icon?: ReactNode
  to?: string
  onSelect?: () => void
  destructive?: boolean
  disabled?: boolean
}

/** 次要操作收在这里。items 里传 null 画一条分隔线。 */
export function Menu({ label, trigger, items, triggerProps, side = 'bottom', align = 'end' }: {
  label: string
  trigger?: ReactNode
  items: (MenuItem | null)[]
  triggerProps?: ButtonProps
  side?: 'top' | 'bottom'
  align?: 'start' | 'end'
}) {
  return (
    <Base.Root>
      <Base.Trigger aria-label={label} render={<Button variant="ghost" size="icon-sm" {...triggerProps} />}>{trigger}</Base.Trigger>
      <Base.Portal>
        <Base.Positioner side={side} align={align} sideOffset={4} className="z-50 outline-none">
          <Base.Popup className={cn(POPUP, 'min-w-40 max-w-[min(420px,var(--available-width))]')}>
            {items.map((item, index) => {
              if (!item) return <Base.Separator key={index} className="my-1 h-px bg-border-default" />
              // 名字可能很长（文件名），放不下就折行。
              const className = cn(POPUP_ITEM, '[overflow-wrap:anywhere]', item.destructive && 'text-error-600')
              return item.to
                ? <Base.Item key={item.label} disabled={item.disabled} className={className} render={<Link to={item.to} />}>{item.icon}{item.label}</Base.Item>
                : <Base.Item key={item.label} disabled={item.disabled} className={className} onClick={item.onSelect}>{item.icon}{item.label}</Base.Item>
            })}
          </Base.Popup>
        </Base.Positioner>
      </Base.Portal>
    </Base.Root>
  )
}
