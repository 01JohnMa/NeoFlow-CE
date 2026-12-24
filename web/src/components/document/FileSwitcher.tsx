import { CircleAlert, Loader2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

export interface SwitchableFile {
  id: string
  name: string
  state?: 'running' | 'failed'
  /** 失败原因或当前状态，悬停可见。 */
  note?: string
}

/** 这次处理的几份文件，点一份看它的内容。给了 onRemove 才能移除。 */
export function FileSwitcher({ label, files, selected, onSelect, onRemove }: {
  label: string
  files: SwitchableFile[]
  selected: string | null
  onSelect: (id: string) => void
  onRemove?: (id: string) => void
}) {
  return (
    <ul aria-label={label} className="flex min-w-0 gap-1.5 overflow-x-auto">
      {files.map((file) => {
        const active = file.id === selected
        return (
          <li key={file.id} className={cn('flex h-8 shrink-0 items-center rounded', active ? 'bg-primary-50 text-primary-700' : 'bg-bg-tertiary text-text-secondary')}>
            <Button variant="ghost" size="sm" className={cn('h-8 bg-transparent font-normal hover:bg-transparent', active && 'font-medium text-primary-700 hover:text-primary-700', onRemove && 'pr-1')} aria-pressed={active} title={file.note} onClick={() => onSelect(file.id)}>
              {file.state === 'running' && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-label="处理中" />}
              {file.state === 'failed' && <CircleAlert className="h-3.5 w-3.5 text-error-600" aria-label="失败" />}
              <span className="max-w-44 truncate">{file.name}</span>
            </Button>
            {onRemove && <Button variant="ghost" size="icon-sm" className="h-8 w-7 hover:bg-transparent" aria-label={`移除 ${file.name}`} onClick={() => onRemove(file.id)}><X className="h-3.5 w-3.5" /></Button>}
          </li>
        )
      })}
    </ul>
  )
}
