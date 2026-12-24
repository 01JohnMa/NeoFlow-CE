import { Select as Base } from '@base-ui/react/select'
import { Check, ChevronDown } from 'lucide-react'
import { cn } from '@/lib/utils'
import { CONTROL } from './control'
import { POPUP, POPUP_ITEM } from './popup'

export interface SelectOption<T extends string = string> {
  value: T
  label: string
  disabled?: boolean
}

/** 从固定选项里选一个。空字符串也是合法的值，用来表示“全部”。 */
export function Select<T extends string>({ options, value, onChange, placeholder, disabled, className, id, ...aria }: {
  options: readonly SelectOption<T>[]
  value: T
  onChange: (value: T) => void
  /** value 不在选项里时显示。 */
  placeholder?: string
  disabled?: boolean
  /** 用来定宽。 */
  className?: string
  id?: string
  'aria-label'?: string
  'aria-describedby'?: string
  'aria-invalid'?: boolean
}) {
  const current = options.find((option) => option.value === value)
  return (
    <Base.Root items={options} value={value} disabled={disabled} onValueChange={(next) => { if (next !== null) onChange(next as T) }}>
      <Base.Trigger id={id} className={cn(CONTROL, 'flex h-9 cursor-pointer items-center justify-between gap-2 pl-3 pr-2.5 text-left', className)} {...aria}>
        <span className={cn('truncate', !current && 'text-text-muted')}>{current?.label ?? placeholder ?? '请选择'}</span>
        <Base.Icon className="shrink-0 text-text-muted"><ChevronDown className="h-4 w-4" /></Base.Icon>
      </Base.Trigger>
      <Base.Portal>
        <Base.Positioner sideOffset={4} alignItemWithTrigger={false} className="z-50 outline-none">
          <Base.Popup className={cn(POPUP, 'min-w-[var(--anchor-width)] max-w-[min(420px,var(--available-width))]')}>
            {options.map((option) => (
              <Base.Item key={option.value} value={option.value} disabled={option.disabled} className={cn(POPUP_ITEM, 'justify-between')}>
                <Base.ItemText className="min-w-0 break-words">{option.label}</Base.ItemText>
                <Base.ItemIndicator className="shrink-0 text-primary-700"><Check className="h-4 w-4" /></Base.ItemIndicator>
              </Base.Item>
            ))}
          </Base.Popup>
        </Base.Positioner>
      </Base.Portal>
    </Base.Root>
  )
}
