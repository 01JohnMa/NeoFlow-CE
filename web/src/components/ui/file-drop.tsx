import { useRef, useState, type ReactNode } from 'react'
import { Upload } from 'lucide-react'
import { cn } from '@/lib/utils'

/** 选文件的唯一入口：点击、拖入、键盘都可用。compact 用在已有内容的旁边。 */
export function FileDrop({ onFiles, accept, multiple = true, disabled, hint, label = '选择文件，或拖到这里', compact, className }: {
  onFiles: (files: File[]) => void
  accept?: string
  multiple?: boolean
  disabled?: boolean
  hint?: ReactNode
  label?: string
  compact?: boolean
  className?: string
}) {
  const input = useRef<HTMLInputElement>(null)
  const [over, setOver] = useState(false)
  const pick = (files: File[]) => { if (files.length && !disabled) onFiles(multiple ? files : files.slice(0, 1)) }
  return (
    <>
      <button
        type="button"
        disabled={disabled}
        className={cn(
          'flex w-full flex-col items-center justify-center gap-1 rounded-lg border border-dashed px-4 text-center transition-colors disabled:cursor-not-allowed disabled:opacity-60',
          compact ? 'py-4' : 'py-8',
          over ? 'border-primary-600 bg-primary-50' : 'border-border-strong bg-bg-card hover:border-primary-600',
          className,
        )}
        onClick={() => input.current?.click()}
        onDragOver={(event) => { event.preventDefault(); setOver(true) }}
        onDragLeave={() => setOver(false)}
        onDrop={(event) => { event.preventDefault(); setOver(false); pick(Array.from(event.dataTransfer.files)) }}
      >
        <span className="flex items-center gap-2 text-sm font-medium text-primary-700"><Upload className="h-4 w-4" aria-hidden="true" />{label}</span>
        {hint && <span className="text-xs text-text-muted">{hint}</span>}
      </button>
      <input
        ref={input}
        type="file"
        aria-label={label}
        accept={accept}
        multiple={multiple}
        className="hidden"
        onChange={(event) => { pick(Array.from(event.target.files ?? [])); event.target.value = '' }}
      />
    </>
  )
}
