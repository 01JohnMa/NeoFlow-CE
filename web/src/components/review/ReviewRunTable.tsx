import { Button } from '@/components/ui/button'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import type { ReviewRow } from '@/hooks/useReviewJobs'
import { orderChecks, resultSummary } from '@/lib/review'

const STATES = { active: '审核中', done: '已审核', failed: '失败' } as const

/** 几份文档各审各的：一行一份，点一行在下面看它的结果。 */
export function ReviewRunTable({ rows, shown, onSelect }: {
  rows: ReviewRow[]
  shown?: ReviewRow
  onSelect: (document: { documentId: string; name: string }) => void
}) {
  return (
    <Table>
      <THead><TH>文件</TH><TH>结果</TH><TH>状态</TH></THead>
      <tbody>
        {rows.map((row) => {
          const [document] = row.entry.documents
          const stored = row.result.data
          return (
            <TR key={document.documentId} selected={row === shown} className="cursor-pointer" onClick={() => onSelect(document)}>
              <TD main className="min-w-24"><Button variant="link" className="block max-w-full truncate text-text-primary" title={document.name} onClick={() => onSelect(document)}>{document.name}</Button></TD>
              <TD className="min-w-32 whitespace-normal py-2">{stored ? resultSummary(orderChecks(stored.result.checks, stored.decisions)) : ''}</TD>
              <TD muted>{STATES[row.state]}</TD>
            </TR>
          )
        })}
      </tbody>
    </Table>
  )
}
