import { useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronRight, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Select } from '@/components/ui/select'
import { Textarea } from '@/components/ui/textarea'
import { newCheck, pasteChecks, SEVERITY_LABELS, type DraftCheck, type Severity } from '@/lib/review'

const SEVERITIES = (['high', 'medium', 'low'] as const).map((value) => ({ value, label: SEVERITY_LABELS[value] }))

/** 审核点清单：平时一行一条，点开才改；一套清单常有十几条，全摊开就看不到头。 */
export function CheckEditor({ checks, errors, onChange }: {
  checks: DraftCheck[]
  /** 按行的 key。 */
  errors: Record<string, string>
  onChange: (checks: DraftCheck[]) => void
}) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set())
  const names = useRef(new Map<string, HTMLInputElement>())
  const rowButtons = useRef(new Map<string, HTMLButtonElement>())
  // 展开、收起、添加会换掉正在用的控件，画好后把焦点接过去。
  const pendingFocus = useRef<{ key: string; on: 'name' | 'row' } | null>(null)

  useEffect(() => {
    const next = pendingFocus.current
    if (!next) return
    pendingFocus.current = null
    const target = next.on === 'name' ? names.current.get(next.key) : rowButtons.current.get(next.key)
    target?.focus()
  })

  const setExpanded = (key: string, expanded: boolean) => setOpen((current) => {
    const next = new Set(current)
    if (expanded) next.add(key)
    else next.delete(key)
    return next
  })
  const patch = (key: string, value: Partial<DraftCheck>) => {
    // 正在写的那条不能因为填上了名称就收起来
    if (!open.has(key)) setExpanded(key, true)
    onChange(checks.map((row) => (row.key === key ? { ...row, ...value } : row)))
  }
  const remove = (key: string) => {
    const rest = checks.filter((row) => row.key !== key)
    onChange(rest.length ? rest : [newCheck()])
  }

  return (
    <div className="space-y-3">
      <p className="text-sm font-medium">审核点{checks.length > 1 && <span className="font-normal text-text-secondary">，共 {checks.length} 条</span>}</p>
      <ul className="divide-y divide-border-default border-y border-border-default">
        {checks.map((row, index) => {
          const error = errors[row.key]
          const errorId = `${row.key}-error`
          const removeButton = (
            <Button variant="ghost" size="icon-sm" aria-label={`删除审核点 ${row.name || index + 1}`} disabled={checks.length === 1 && !row.name && !row.requirement} onClick={() => remove(row.key)}>
              <Trash2 className="h-4 w-4" />
            </Button>
          )
          if (!open.has(row.key) && !error && row.name.trim()) {
            return (
              <li key={row.key} className="flex items-start gap-1 py-1">
                <Button variant="ghost" className="h-auto min-w-0 flex-1 items-start justify-start gap-2 whitespace-normal px-0 py-1.5 text-left font-normal text-text-primary" aria-expanded={false}
                  ref={(node) => { if (node) rowButtons.current.set(row.key, node); else rowButtons.current.delete(row.key) }}
                  onClick={() => { pendingFocus.current = { key: row.key, on: 'name' }; setExpanded(row.key, true) }}
                >
                  <ChevronRight className="mt-0.5 h-4 w-4 shrink-0 text-text-muted" aria-hidden="true" />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-baseline gap-2">
                      <span className="min-w-0 break-words font-medium">{row.name}</span>
                      <span className="shrink-0 text-xs text-text-muted">严重程度{SEVERITY_LABELS[row.severity]}</span>
                    </span>
                    {row.requirement && <span className="line-clamp-2 break-words text-text-secondary">{row.requirement}</span>}
                  </span>
                </Button>
                {removeButton}
              </li>
            )
          }
          return (
            <li key={row.key} className="space-y-1.5 py-2.5">
              <div className="flex items-center gap-2">
                <Button variant="ghost" size="icon-sm" className="-mr-1 -ml-1.5" aria-expanded aria-label={`收起审核点 ${row.name || index + 1}`} disabled={!row.name.trim() || !!error} onClick={() => { pendingFocus.current = { key: row.key, on: 'row' }; setExpanded(row.key, false) }}>
                  <ChevronDown className="h-4 w-4" />
                </Button>
                <Input
                  ref={(node) => { if (node) names.current.set(row.key, node); else names.current.delete(row.key) }}
                  className="min-w-0 flex-1"
                  aria-label={`审核点 ${index + 1} 的名称`}
                  placeholder="审核点名称，可以一次粘贴多行"
                  aria-invalid={error ? true : undefined}
                  aria-describedby={error ? errorId : undefined}
                  value={row.name}
                  onChange={(event) => patch(row.key, { name: event.target.value })}
                  onPaste={(event) => {
                    const next = pasteChecks(checks, row.key, event.clipboardData.getData('text'))
                    if (!next) return
                    event.preventDefault()
                    onChange(next)
                  }}
                />
                <Select<Severity> className="w-20 shrink-0" aria-label={`审核点 ${index + 1} 的严重程度`} options={SEVERITIES} value={row.severity} onChange={(severity) => patch(row.key, { severity })} />
                {removeButton}
              </div>
              <Textarea
                className="min-h-9 [field-sizing:content]"
                rows={1}
                aria-label={`审核点 ${index + 1} 的要求`}
                placeholder="怎么算符合（选填，不写就按名称判断）"
                value={row.requirement}
                onChange={(event) => patch(row.key, { requirement: event.target.value })}
              />
              {error && <p id={errorId} role="alert" className="text-xs text-error-600">{error}</p>}
            </li>
          )
        })}
      </ul>
      <Button
        variant="secondary"
        size="sm"
        onClick={() => {
          const row = newCheck()
          pendingFocus.current = { key: row.key, on: 'name' }
          onChange([...checks, row])
        }}
      >
        <Plus className="h-4 w-4" />添加审核点
      </Button>
    </div>
  )
}
