import { useState, type ReactNode } from 'react'
import { ChevronDown, ChevronRight, Copy, Download } from 'lucide-react'
import { Badge, type BadgeTone } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { PageChip } from '@/components/ui/evidence'
import { Notice } from '@/components/ui/notice'
import { Segmented } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toastStore'
import { describeApiError } from '@/lib/apiError'
import { downloadText, toCsv } from '@/lib/resultExport'
import {
  calculationText, filterChecks, headline, needsAttention, orderChecks, reviewTableRows, SEVERITY_LABELS, STATUS_LABELS, unreadNotice,
  type CheckItem, type Decisions, type DecisionStatus, type Evidence, type ResultFilter, type ReviewResult, type ReviewStatus,
} from '@/lib/review'
import { cn, formatDate } from '@/lib/utils'

// 红色只给不符合；符合是常态，不上色。
const TONES: Record<ReviewStatus, BadgeTone> = {
  pass: 'neutral', fail: 'error', not_found: 'warning', undetermined: 'warning', not_applicable: 'neutral',
}

const FILTERS: { value: ResultFilter; label: string }[] = [
  { value: 'attention', label: '有问题' },
  { value: 'all', label: '全部' },
  { value: 'pass', label: '符合' },
  { value: 'not_applicable', label: '不适用' },
]

const CHOICES: DecisionStatus[] = ['pass', 'fail', 'not_applicable']

interface Actions {
  documentNames: Record<string, string>
  onShowQuote?: (evidence: Evidence) => void
  onDecide: (checkNo: number, status: DecisionStatus, note: string) => Promise<void>
  onWithdraw: (checkNo: number) => Promise<void>
}

function DecisionBox({ item, onDecide, onWithdraw }: { item: CheckItem } & Pick<Actions, 'onDecide' | 'onWithdraw'>) {
  const { checkNo, check, decision } = item
  const [note, setNote] = useState('')
  const [saving, setSaving] = useState<DecisionStatus | 'withdraw' | null>(null)
  const [error, setError] = useState('')

  const run = async (action: DecisionStatus | 'withdraw', work: () => Promise<void>) => {
    setError('')
    setSaving(action)
    try {
      await work()
      setNote('')
    } catch (cause) {
      setError(describeApiError(cause, action === 'withdraw' ? '撤销失败，请稍后重试' : '记录结论失败，请稍后重试'))
    } finally {
      setSaving(null)
    }
  }
  const decide = (status: DecisionStatus) => void run(status, () => onDecide(checkNo, status, note))
  // 没提到和无法判断没有可同意的结论，只能改。
  const agreed = CHOICES.find((status) => status === check.status)

  return (
    <div className="space-y-2 border-t border-border-default pt-3">
      {decision ? (
        <>
          <p>人工结论：<span className="font-medium">{STATUS_LABELS[decision.status]}</span>（程序结论：{STATUS_LABELS[check.status]}）</p>
          <p className="text-text-muted">{decision.decided_by_name || '未知用户'}，{formatDate(decision.decided_at)}</p>
          {decision.note && <p className="whitespace-pre-wrap break-words">备注：{decision.note}</p>}
          <Button variant="secondary" size="sm" loading={saving === 'withdraw'} onClick={() => void run('withdraw', () => onWithdraw(checkNo))}>撤销人工结论</Button>
        </>
      ) : (
        <>
          <Textarea className="min-h-9 [field-sizing:content]" rows={1} maxLength={2000} aria-label={`${check.name} 的备注`} placeholder="备注（选填）" value={note} onChange={(event) => setNote(event.target.value)} />
          <div className="flex flex-wrap gap-2">
            {agreed && <Button variant="secondary" size="sm" loading={saving === agreed} disabled={!!saving} onClick={() => decide(agreed)}>同意</Button>}
            {CHOICES.filter((status) => status !== agreed).map((status) => (
              <Button key={status} variant="secondary" size="sm" loading={saving === status} disabled={!!saving} onClick={() => decide(status)}>改为{STATUS_LABELS[status]}</Button>
            ))}
          </div>
        </>
      )}
      {error && <Notice tone="error">{error}</Notice>}
    </div>
  )
}

function CheckDetail({ item, documentNames, onShowQuote, onDecide, onWithdraw }: { item: CheckItem } & Actions) {
  const { check } = item
  const several = Object.keys(documentNames).length > 1

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      toast('修改建议已复制')
    } catch {
      toast('复制失败，请手动选中复制')
    }
  }

  const quote = (evidence: Evidence, index: number) => (
    <Button
      key={index}
      variant="ghost"
      className="flex h-auto w-full min-w-0 flex-col items-start gap-1 whitespace-normal px-1 py-1 text-left font-normal text-text-primary"
      onClick={() => onShowQuote?.(evidence)}
    >
      <span className="max-w-full whitespace-pre-wrap break-words rounded-sm bg-evidence px-1">{evidence.quote}</span>
      <span className="flex max-w-full items-center gap-1 text-xs text-text-muted">
        {several && <span className="min-w-0 truncate">{documentNames[evidence.document_id] ?? '文档'}</span>}
        <span className="shrink-0">第</span><PageChip page={evidence.page} /><span className="shrink-0">页</span>
      </span>
    </Button>
  )

  return (
    <div className="space-y-3 pb-3 pl-6">
      {check.requirement && <p className="whitespace-pre-wrap break-words text-text-secondary">要求：{check.requirement}</p>}
      {check.confidence === 'low' && <p className="text-warning-600">把握不大，建议人工看一眼</p>}
      {check.issues.map((issue, index) => (
        <div key={index} className="space-y-1.5">
          <p className="whitespace-pre-wrap break-words">{issue.description}</p>
          {issue.evidence.map(quote)}
          {issue.suggestion && (
            <div className="flex items-start gap-2">
              <p className="min-w-0 flex-1 whitespace-pre-wrap break-words">建议：{issue.suggestion}</p>
              <Button variant="ghost" size="sm" onClick={() => void copy(issue.suggestion!)}><Copy className="h-3.5 w-3.5" />复制</Button>
            </div>
          )}
        </div>
      ))}
      {check.evidence.map(quote)}
      {!!check.calculations.length && (
        <div className="space-y-0.5">
          <p className="text-text-secondary">程序核算</p>
          {check.calculations.map((calculation, index) => (
            <p key={index} className={cn('break-words tabular-nums', !calculation.holds && 'text-error-600')}>{calculationText(calculation)}</p>
          ))}
        </div>
      )}
      <DecisionBox item={item} onDecide={onDecide} onWithdraw={onWithdraw} />
    </div>
  )
}

export function ReviewResultView({ result, decisions, onExportTable, extraExport, ...actions }: {
  result: ReviewResult
  decisions: Decisions
  /** 几份文档各审各的时，导出表格要带上全部文件。 */
  onExportTable?: () => void
  /** 放在“导出表格”旁边。 */
  extraExport?: ReactNode
} & Actions) {
  const items = orderChecks(result.checks, decisions)
  const hasAttention = items.some((item) => needsAttention(item.status))
  const [picked, setFilter] = useState<ResultFilter | null>(null)
  const filter = picked ?? (hasAttention ? 'attention' : 'all')
  // 默认打开第一条有问题的。
  const [open, setOpen] = useState<ReadonlySet<number>>(() => new Set(items.filter((item) => needsAttention(item.status)).slice(0, 1).map((item) => item.checkNo)))
  const shown = filterChecks(items, filter)
  const unread = unreadNotice(result.documents, actions.documentNames)

  const toggle = (checkNo: number) => setOpen((current) => {
    const next = new Set(current)
    if (!next.delete(checkNo)) next.add(checkNo)
    return next
  })

  return (
    <section className="space-y-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-base font-semibold text-text-primary">{headline(items)}</p>
        <div className="flex flex-wrap items-center gap-1">
          <Button variant="ghost" size="sm" onClick={onExportTable ?? (() => downloadText('审核结果.csv', toCsv(reviewTableRows(result.checks, decisions, actions.documentNames)), 'text/csv'))}>
            <Download className="h-4 w-4" />导出表格
          </Button>
          {extraExport}
        </div>
      </div>
      {unread && <Notice tone="warning">{unread}</Notice>}
      <Segmented label="看哪些审核点" className="max-w-full overflow-x-auto" options={FILTERS} value={filter} onChange={setFilter} />
      {!shown.length && <p className="py-4 text-text-secondary">{filter === 'attention' ? '没有问题。' : '没有这一类。'}</p>}
      <ul className="divide-y divide-border-default">
        {shown.map((item) => {
          const { check, checkNo, status, decision } = item
          const expanded = open.has(checkNo)
          const Chevron = expanded ? ChevronDown : ChevronRight
          return (
            <li key={checkNo}>
              <Button variant="ghost" className="flex h-auto w-full min-w-0 items-start justify-start gap-2 whitespace-normal px-0 py-2 text-left font-normal text-text-primary hover:text-text-primary" aria-expanded={expanded} onClick={() => toggle(checkNo)}>
                <Chevron className="mt-0.5 h-4 w-4 shrink-0 text-text-muted" aria-hidden="true" />
                <span className="min-w-0 flex-1 space-y-0.5">
                  <span className="flex flex-wrap items-center gap-x-2">
                    <span className="min-w-0 break-words font-medium">{check.name}</span>
                    <span className={cn('shrink-0 text-xs', check.severity === 'high' ? 'font-semibold text-text-primary' : 'text-text-muted')}>严重程度{SEVERITY_LABELS[check.severity]}</span>
                    <Badge tone={TONES[status]}>{STATUS_LABELS[status]}</Badge>
                    {decision && <Badge tone="accent">{decision.status === check.status ? '人工已同意' : '人工改过'}</Badge>}
                  </span>
                  <span className="block break-words text-text-secondary">{check.conclusion}</span>
                </span>
              </Button>
              {expanded && <CheckDetail item={item} {...actions} />}
            </li>
          )
        })}
      </ul>
    </section>
  )
}
