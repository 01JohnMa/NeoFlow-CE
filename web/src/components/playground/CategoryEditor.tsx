import { useEffect, useRef, useState } from 'react'
import { Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { newCategory, pasteCategories, type DraftCategory } from '@/lib/sorting'

/** 类别清单：每行一个名称加一段可选的说明。 */
export function CategoryEditor({ categories, errors, onChange }: {
  categories: DraftCategory[]
  /** 按行的 key。 */
  errors: Record<string, string>
  onChange: (categories: DraftCategory[]) => void
}) {
  const [focusKey, setFocusKey] = useState<string | null>(null)
  const names = useRef(new Map<string, HTMLInputElement>())

  useEffect(() => {
    if (focusKey) names.current.get(focusKey)?.focus()
  }, [focusKey])

  const patch = (key: string, value: Partial<DraftCategory>) => onChange(categories.map((row) => (row.key === key ? { ...row, ...value } : row)))
  const remove = (key: string) => {
    const rest = categories.filter((row) => row.key !== key)
    onChange(rest.length ? rest : [newCategory()])
  }

  return (
    <div className="space-y-2">
      <div className="flex gap-2 text-sm font-medium" aria-hidden>
        <span className="w-2/5 sm:w-1/3">类别</span>
        <span className="flex-1">什么样的内容归到这一类（选填）</span>
      </div>
      <ul className="space-y-2">
        {categories.map((row, index) => {
          const error = errors[row.key]
          const errorId = `${row.key}-error`
          return (
            <li key={row.key}>
              <div className="flex items-start gap-2">
                <Input
                  ref={(node) => { if (node) names.current.set(row.key, node); else names.current.delete(row.key) }}
                  className="w-2/5 shrink-0 sm:w-1/3"
                  aria-label={`类别 ${index + 1} 的名称`}
                  aria-invalid={error ? true : undefined}
                  aria-describedby={error ? errorId : undefined}
                  value={row.name}
                  onChange={(event) => patch(row.key, { name: event.target.value })}
                  onPaste={(event) => {
                    const next = pasteCategories(categories, row.key, event.clipboardData.getData('text'))
                    if (!next) return
                    event.preventDefault()
                    onChange(next)
                  }}
                />
                {/* 一行高，写长了自己长高；不支持 field-sizing 的浏览器可以拖动右下角 */}
                <Textarea
                  className="min-h-9 min-w-0 flex-1 [field-sizing:content]"
                  rows={1}
                  aria-label={`类别 ${index + 1} 的说明`}
                  value={row.description}
                  onChange={(event) => patch(row.key, { description: event.target.value })}
                />
                <Button variant="ghost" size="icon-sm" className="mt-0.5" aria-label={`删除类别 ${row.name || index + 1}`} disabled={categories.length === 1 && !row.name && !row.description} onClick={() => remove(row.key)}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
              {error && <p id={errorId} role="alert" className="mt-1 text-xs text-error-600">{error}</p>}
            </li>
          )
        })}
      </ul>
      <Button
        variant="secondary"
        size="sm"
        onClick={() => {
          const row = newCategory()
          onChange([...categories, row])
          setFocusKey(row.key)
        }}
      >
        <Plus className="h-4 w-4" />添加类别
      </Button>
    </div>
  )
}
