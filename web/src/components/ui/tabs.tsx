import { useRef, type KeyboardEvent } from 'react'
import { cn } from '@/lib/utils'

interface Option<T extends string> {
  value: T
  label: string
}

interface Props<T extends string> {
  label: string
  options: readonly Option<T>[]
  value: T
  onChange: (value: T) => void
  className?: string
  /** 给了就按 `<id>-tab-<值>`、`<id>-panel-<值>` 和面板互相指认。 */
  id?: string
}

/** 左右方向键在选项间移动，Tab 键只停一次。 */
function useArrowKeys<T extends string>(options: readonly Option<T>[], value: T, onChange: (value: T) => void) {
  const root = useRef<HTMLDivElement>(null)
  const onKeyDown = (event: KeyboardEvent) => {
    const step = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0
    if (!step) return
    event.preventDefault()
    const next = (options.findIndex((option) => option.value === value) + step + options.length) % options.length
    onChange(options[next].value)
    root.current?.querySelectorAll<HTMLElement>('button')[next]?.focus()
  }
  return { root, onKeyDown }
}

/** 切换同一对象的不同内容（概览 / 字段 / 修订）。 */
export function Tabs<T extends string>({ label, options, value, onChange, className, id }: Props<T>) {
  const { root, onKeyDown } = useArrowKeys(options, value, onChange)
  return (
    <div ref={root} role="tablist" aria-label={label} className={cn('flex gap-5 overflow-x-auto overflow-y-hidden border-b border-border-default', className)} onKeyDown={onKeyDown}>
      {options.map((option) => {
        const active = option.value === value
        return (
          <button
            key={option.value}
            type="button"
            role="tab"
            id={id && `${id}-tab-${option.value}`}
            aria-controls={id && active ? `${id}-panel-${option.value}` : undefined}
            aria-selected={active}
            tabIndex={active ? 0 : -1}
            className={cn('h-10 whitespace-nowrap border-b-2 text-sm', active ? 'border-primary-600 font-medium text-text-primary' : 'border-transparent text-text-secondary hover:text-text-primary')}
            onClick={() => onChange(option.value)}
          >
            {option.label}
          </button>
        )
      })}
    </div>
  )
}

/** 切换同一份内容的看法或范围（全部 / 解析 / 抽取），放在工具条里，与输入框等高。 */
export function Segmented<T extends string>({ label, options, value, onChange, className }: Props<T>) {
  const { root, onKeyDown } = useArrowKeys(options, value, onChange)
  return (
    <div ref={root} role="radiogroup" aria-label={label} className={cn('inline-flex h-9 shrink-0 rounded bg-bg-tertiary p-0.5', className)} onKeyDown={onKeyDown}>
      {options.map((option) => {
        const active = option.value === value
        return (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={active}
            tabIndex={active ? 0 : -1}
            className={cn('flex-auto whitespace-nowrap rounded-[5px] px-3 text-sm', active ? 'bg-bg-card font-medium text-text-primary shadow-sm' : 'text-text-secondary hover:text-text-primary')}
            onClick={() => onChange(option.value)}
          >
            {option.label}
          </button>
        )
      })}
    </div>
  )
}
