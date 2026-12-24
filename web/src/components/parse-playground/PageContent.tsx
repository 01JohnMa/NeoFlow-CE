import { useEffect, useRef, type ReactNode } from 'react'
import { blockToText, tableRows } from '@/lib/parseContent'
import { Table } from '@/components/ui/table'
import { cn } from '@/lib/utils'
import type { ParseBlock, ParsePage } from '@/types'

function BlockBody({ block }: { block: ParseBlock }): ReactNode {
  if (block.type === 'doc_title' || block.type === 'paragraph_title') {
    return <h3 className={cn('font-semibold text-text-primary', block.type === 'doc_title' ? 'text-lg' : 'text-base')}>{block.text}</h3>
  }
  if (block.type === 'table') {
    const rows = block.table_html ? tableRows(block.table_html) : []
    if (!rows.length) return <pre className="whitespace-pre-wrap break-words text-xs text-text-secondary">{blockToText(block)}</pre>
    return (
      <Table plain className="border-collapse text-xs">
          <tbody>
            {rows.map((row, i) => (
              <tr key={i}>
                {row.map((cell, j) => (
                  <td key={j} colSpan={cell.colSpan} rowSpan={cell.rowSpan} className={cn('border border-border-default px-2 py-1 align-top', cell.header && 'bg-bg-secondary font-medium')}>{cell.text}</td>
                ))}
              </tr>
            ))}
          </tbody>
      </Table>
    )
  }
  if (block.type === 'equation') {
    return <code className="block overflow-x-auto rounded bg-bg-secondary p-2 font-mono text-sm">{block.latex || block.text || ''}</code>
  }
  if (block.type === 'image' || block.type === 'chart') {
    return <p className="text-sm text-text-muted">{block.text || (block.type === 'chart' ? '[图表]' : '[图片]')}</p>
  }
  return <p className="whitespace-pre-wrap break-words text-sm text-text-primary">{block.text}</p>
}

/** 按页块确定性渲染（不用原始 HTML，不加载外部资源）。给了 onSelectBlock 时可点选，与页面图联动。 */
export function PageContent({
  page,
  selectedBlockId,
  onSelectBlock,
}: {
  page: ParsePage
  selectedBlockId?: string | null
  onSelectBlock?: (blockId: string) => void
}) {
  const selectedRef = useRef<HTMLDivElement>(null)
  const blocks = [...page.blocks].sort((a, b) => a.reading_order - b.reading_order)

  useEffect(() => {
    selectedRef.current?.scrollIntoView({ block: 'nearest' })
  }, [selectedBlockId])

  if (blocks.length === 0) {
    return <p className="py-8 text-center text-sm text-text-secondary">这一页没有文字内容。</p>
  }

  return (
    <article className="space-y-1">
      {blocks.map((block) => {
        const selected = block.id === selectedBlockId
        return (
          <div
            key={block.id}
            ref={selected ? selectedRef : undefined}
            className={cn(
              'rounded border border-transparent px-2 py-1',
              onSelectBlock && 'cursor-pointer hover:bg-bg-hover',
              selected && 'border-primary-600 bg-primary-50',
            )}
            {...(onSelectBlock && {
              role: 'button',
              tabIndex: 0,
              'aria-pressed': selected,
              onClick: () => onSelectBlock(block.id),
              onKeyDown: (event: React.KeyboardEvent) => {
                if (event.key !== 'Enter' && event.key !== ' ') return
                event.preventDefault()
                onSelectBlock(block.id)
              },
            })}
          >
            <BlockBody block={block} />
          </div>
        )
      })}
    </article>
  )
}
