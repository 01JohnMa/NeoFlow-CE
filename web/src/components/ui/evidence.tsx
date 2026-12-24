import { cn } from '@/lib/utils'

const PAGE = 'inline-block min-w-6 rounded-sm bg-evidence px-1.5 text-center text-xs leading-5 tabular-nums text-text-primary'

/** 来源页码，荧光黄。给了 onClick 就能点回原文。 */
export function PageChip({ page, of, onClick }: { page: number; of?: string; onClick?: () => void }) {
  if (!onClick) return <span className={PAGE} title={`第 ${page} 页`}>{page}</span>
  return <button type="button" aria-label={`查看${of || '该项'}在第 ${page} 页的来源`} className={cn(PAGE, 'hover:bg-evidence-strong/40')} onClick={onClick}>{page}</button>
}

/** 能点回原文的值：看起来是普通文字，悬停才出现下划线。 */
export function EvidenceValue({ text, path, active, onClick }: { text: string; path: string; active?: boolean; onClick?: () => void }) {
  if (!onClick) return <span className="whitespace-pre-wrap break-words">{text}</span>
  return (
    <button
      type="button"
      data-path={path}
      className={cn('max-w-full whitespace-pre-wrap break-words text-left decoration-evidence-strong decoration-2 underline-offset-4 hover:underline', active && '!outline-none')}
      onClick={onClick}
    >
      {text}
    </button>
  )
}
