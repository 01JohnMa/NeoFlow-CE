import type { Row } from '@/lib/compare'
import { cn } from '@/lib/utils'

/** 一处改动连同前后文读成一句话：旧的划掉，新的标绿加下划线。 */
export function ChangeText({ row }: { row: Row }) {
  const { type, before, after } = row
  // 删掉的话，前后文只在原来那份里是完整的。
  const around = type === 'removed' ? before : after
  return (
    <>
      <span className="text-text-muted">{(type === 'changed' ? before : around).context_before}</span>
      {type === 'moved' ? <span className="text-text-primary">{after.text}</span> : (
        <>
          {before.text && <del className={cn('text-text-secondary', after.text && 'mr-1')}>{before.text}</del>}
          {after.text && <ins className="font-medium text-primary-700 underline underline-offset-2">{after.text}</ins>}
        </>
      )}
      <span className="text-text-muted">{around.context_after}</span>
    </>
  )
}
