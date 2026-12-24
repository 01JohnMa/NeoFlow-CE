/** 审核的规则与结果：类型、编辑中的草稿、提交前校验、结果的排序和计数。上限与后端一致。 */

export type Severity = 'high' | 'medium' | 'low'
export type ReviewStatus = 'pass' | 'fail' | 'not_found' | 'not_applicable' | 'undetermined'
export type DecisionStatus = 'pass' | 'fail' | 'not_applicable'

export const SEVERITY_LABELS: Record<Severity, string> = { high: '高', medium: '中', low: '低' }
export const STATUS_LABELS: Record<ReviewStatus, string> = {
  pass: '符合', fail: '不符合', not_found: '没提到', not_applicable: '不适用', undetermined: '无法判断',
}
export const MAX_DOCUMENTS = 10
export const LABEL_MAX = 50

export interface Check {
  name: string
  requirement: string | null
  severity: Severity
}

export interface ReviewRules {
  checks: Check[]
  instructions: string | null
  /** 这份清单预期的几种文档；只是提示，不强制。 */
  document_labels?: string[]
}

export interface Evidence {
  document_id: string
  page: number
  quote: string
  /** 页面内的比例坐标 [x0, y0, x1, y1]，左上角为原点。 */
  box: number[] | null
}

export interface Issue {
  description: string
  suggestion: string | null
  evidence: Evidence[]
}

export interface Calculation {
  about: string | null
  left: string
  op: '=' | '!=' | '<' | '<=' | '>' | '>='
  right: string
  holds: boolean
}

export interface CheckResult extends Check {
  status: ReviewStatus
  confidence: 'high' | 'medium' | 'low'
  conclusion: string
  /** 符合的依据；符合却为空，表示要求“没有某种内容”，读完确实没有。 */
  evidence: Evidence[]
  /** 不符合或没提到时，逐个写出的问题。 */
  issues: Issue[]
  calculations: Calculation[]
}

export interface ReviewResult {
  documents: { document_id: string; name: string; label: string | null; page_count: number; unread_pages?: number[] }[]
  summary: Record<ReviewStatus, number>
  /** 按规则顺序；下标就是 check_no。 */
  checks: CheckResult[]
}

export interface Decision {
  status: DecisionStatus
  note: string | null
  decided_by_name: string | null
  decided_at: string
}

export type Decisions = Record<string, Decision>

/* ---- 编辑中的草稿 ---- */

export interface DraftCheck {
  key: string
  name: string
  requirement: string
  severity: Severity
}

export interface ReviewDraft {
  checks: DraftCheck[]
  instructions: string
  documentLabels: string[]
}

let sequence = 0
export const newCheck = (name = '', requirement = '', severity: Severity = 'medium'): DraftCheck => ({ key: `check-${++sequence}`, name, requirement, severity })

export const emptyReviewDraft = (): ReviewDraft => ({ checks: [newCheck()], instructions: '', documentLabels: [] })

export function draftFromReviewRules(rules: ReviewRules): ReviewDraft {
  const checks = rules.checks.map((item) => newCheck(item.name, item.requirement ?? '', item.severity))
  return {
    checks: checks.length ? checks : [newCheck()],
    instructions: rules.instructions ?? '',
    documentLabels: rules.document_labels ?? [],
  }
}

// 后端按字符数（不是 UTF-16 单元）算长度
const length = (text: string) => [...text].length

// 近似后端的 NFKC + casefold
const foldName = (name: string) => name.trim().normalize('NFKC').toUpperCase().toLowerCase()

export interface ReviewCheckDraft {
  /** 能提交时的规则；一条都没写或有错时为 null。 */
  rules: ReviewRules | null
  rowErrors: Record<string, string>
  instructionsError?: string
  empty: boolean
}

export function checkReviewDraft(draft: ReviewDraft): ReviewCheckDraft {
  const rowErrors: Record<string, string> = {}
  const checks: Check[] = []
  const seen = new Set<string>()
  for (const row of draft.checks) {
    const name = row.name.trim()
    const requirement = row.requirement.trim()
    // 整行没填的忽略，多按一次“添加”不挡提交
    if (!name && !requirement) continue
    const folded = foldName(name)
    if (!name) rowErrors[row.key] = '填上审核点名称'
    else if (length(name) > 200) rowErrors[row.key] = '名称最多 200 个字'
    else if (seen.has(folded)) rowErrors[row.key] = '和上面的审核点重名'
    else if (length(requirement) > 2000) rowErrors[row.key] = '要求最多 2000 个字'
    seen.add(folded)
    checks.push({ name, requirement: requirement || null, severity: row.severity })
  }
  const instructions = draft.instructions.trim()
  const instructionsError = length(instructions) > 5000 ? '补充说明最多 5000 个字'
    : checks.length > 200 ? '审核点最多 200 条，删掉一些' : undefined
  const empty = checks.length === 0
  const valid = !empty && !Object.keys(rowErrors).length && !instructionsError
  return {
    rules: valid ? { checks, instructions: instructions || null, document_labels: draft.documentLabels } : null,
    rowErrors,
    instructionsError,
    empty,
  }
}

/** 同样的规则给出同一个字符串，用来认出“模板没改过”。 */
export function reviewFingerprint(rules: ReviewRules): string {
  return JSON.stringify([
    rules.checks.map((item) => [item.name, item.requirement || '', item.severity]),
    rules.instructions || '',
    rules.document_labels ?? [],
  ])
}

/** 往空的名称框里粘多行：一行一个审核点。不是多行就返回 null，照常粘贴。 */
export function pasteChecks(checks: DraftCheck[], key: string, text: string): DraftCheck[] | null {
  const index = checks.findIndex((row) => row.key === key)
  if (index < 0 || checks[index].name) return null
  const names = text.split(/\r\n|\r|\n/).map((line) => line.trim()).filter(Boolean)
  if (names.length < 2) return null
  return [
    ...checks.slice(0, index),
    { ...checks[index], name: names[0] },
    ...names.slice(1).map((name) => newCheck(name)),
    ...checks.slice(index + 1),
  ]
}

/* ---- 文档身份 ---- */

export interface ReviewDocument {
  documentId: string
  label: string | null
}

export function reviewDocuments(documentIds: string[], labels: Record<string, string>): ReviewDocument[] {
  return documentIds.map((documentId) => ({ documentId, label: labels[documentId]?.trim() || null }))
}

/** 没填过身份的文档，文件名里恰好写着清单预期的一种身份时先替他填上；填过的（包括清空）不动。 */
export function suggestLabels(files: { documentId?: string; name: string }[], expected: string[], chosen: Record<string, string>): Record<string, string> {
  const labels = { ...chosen }
  for (const { documentId, name } of files) {
    if (!documentId || labels[documentId] !== undefined) continue
    const named = expected.filter((label) => name.includes(label))
    if (named.length === 1) labels[documentId] = named[0]
  }
  return labels
}

/** 清单预期、但还没有哪份文档认领的身份。 */
export function missingLabels(expected: string[], documents: ReviewDocument[]): string[] {
  const assigned = new Set(documents.map((item) => item.label))
  return expected.filter((label) => !assigned.has(label))
}

export function labelError(documents: ReviewDocument[]): string | undefined {
  return documents.some((item) => item.label && length(item.label) > LABEL_MAX) ? `文档身份最多 ${LABEL_MAX} 个字` : undefined
}

/** 引文后面怎么称呼一份文档：有身份就用身份，两份身份相同时带上文件名。 */
export function shortNames(documents: { document_id: string; display_name: string; label: string | null }[]): Record<string, string> {
  return Object.fromEntries(documents.map((item) => {
    const repeated = documents.filter((other) => other.label === item.label).length > 1
    return [item.document_id, !item.label ? item.display_name : repeated ? `${item.label}（${item.display_name}）` : item.label]
  }))
}

/* ---- 结果 ---- */

export type ResultFilter = 'attention' | 'all' | 'pass' | 'not_applicable'

const STATUS_ORDER: ReviewStatus[] = ['fail', 'not_found', 'undetermined', 'pass', 'not_applicable']
const SEVERITY_ORDER: Severity[] = ['high', 'medium', 'low']

export interface CheckItem {
  checkNo: number
  check: CheckResult
  decision?: Decision
  /** 有人工结论就用它，否则用程序的。 */
  status: ReviewStatus
}

export const needsAttention = (status: ReviewStatus) => status === 'fail' || status === 'not_found' || status === 'undetermined'

/** 不符合、没提到、无法判断排前面，同一种里严重的在前，再按规则顺序。 */
export function orderChecks(checks: CheckResult[], decisions: Decisions): CheckItem[] {
  return checks
    .map((check, checkNo) => {
      const decision = decisions[String(checkNo)]
      return { checkNo, check, decision, status: decision?.status ?? check.status }
    })
    .sort((a, b) => STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status)
      || SEVERITY_ORDER.indexOf(a.check.severity) - SEVERITY_ORDER.indexOf(b.check.severity)
      || a.checkNo - b.checkNo)
}

export function filterChecks(items: CheckItem[], filter: ResultFilter): CheckItem[] {
  if (filter === 'all') return items
  if (filter === 'attention') return items.filter((item) => needsAttention(item.status))
  return items.filter((item) => item.status === filter)
}

/** 一份结果用一句话说：先说有问题的几条。 */
export function resultSummary(items: CheckItem[]): string {
  const count = (status: ReviewStatus) => items.filter((item) => item.status === status).length
  const attention = (['fail', 'not_found', 'undetermined'] as const)
    .filter((status) => count(status))
    .map((status) => `${count(status)} 条${STATUS_LABELS[status]}`)
  if (attention.length) return attention.join('，')
  if (count('pass') === items.length) return '都符合'
  if (count('not_applicable') === items.length) return '都不适用'
  return `${count('pass')} 条符合，${count('not_applicable')} 条不适用`
}

export function headline(items: CheckItem[]): string {
  const total = items.length
  const summary = resultSummary(items)
  if (items.some((item) => needsAttention(item.status))) {
    const open = items.filter((item) => needsAttention(item.status) && !item.decision).length
    return `${total} 条里有 ${summary}${items.some((item) => item.decision) ? `；${open ? `还有 ${open} 条没确认` : '都确认过了'}` : ''}`
  }
  return summary.startsWith('都') ? `${total} 条${summary}` : `${total} 条里 ${summary}`
}

const OPERATORS: Record<Calculation['op'], string> = { '=': '=', '!=': '≠', '<': '<', '<=': '≤', '>': '>', '>=': '≥' }

export function calculationText({ about, left, op, right, holds }: Calculation): string {
  return `${about ? `${about}：` : ''}${left} ${OPERATORS[op]} ${right}，${holds ? '成立' : '不成立'}`
}

export function reviewTableRows(checks: CheckResult[], decisions: Decisions, documentNames: Record<string, string>): string[][] {
  return [
    ['审核点', '要求', '严重程度', '程序结论', '人工结论', '备注', '说明', '依据', '修改建议', '程序核算'],
    ...checks.map((check, checkNo) => {
      const decision = decisions[String(checkNo)]
      return [
        check.name,
        check.requirement ?? '',
        SEVERITY_LABELS[check.severity],
        STATUS_LABELS[check.status],
        decision ? STATUS_LABELS[decision.status] : '',
        decision?.note ?? '',
        [check.conclusion, ...check.issues.map((issue) => issue.description)].filter(Boolean).join('\n'),
        [...check.evidence, ...check.issues.flatMap((issue) => issue.evidence)]
          .map((item) => `${documentNames[item.document_id] ?? '文档'} 第${item.page}页「${item.quote}」`).join('\n'),
        check.issues.flatMap((issue) => issue.suggestion ?? []).join('\n'),
        check.calculations.map(calculationText).join('\n'),
      ]
    }),
  ]
}

/** 几份文档各审各的时合成一张表，第一列写明是哪个文件。 */
export function reviewTableRowsByFile(files: { name: string; checks: CheckResult[]; decisions: Decisions; documentNames: Record<string, string> }[]): string[][] {
  const [header] = reviewTableRows([], {}, {})
  return [
    ['文件', ...header],
    ...files.flatMap((file) => reviewTableRows(file.checks, file.decisions, file.documentNames).slice(1).map((row) => [file.name, ...row])),
  ]
}

/* ---- 一起审还是分开审 ---- */

export type ReviewMode = 'together' | 'separately'

/** 清单写了预期哪几种文档，说明它们要对着看；没写就各审各的。用户选过就用选的。 */
export const reviewMode = (picked: ReviewMode | null, documentLabels: string[]): ReviewMode =>
  picked ?? (documentLabels.length ? 'together' : 'separately')

export type ReviewRunState = 'active' | 'done' | 'failed'

/** 分开审时这次要提交哪几份：没按这套审过的、失败的；全都审过了就整批重来（rerun）。 */
export function separateTargets<T>(documents: T[], stateOf: (document: T) => ReviewRunState | undefined): { targets: T[]; rerun: boolean } {
  const rerun = documents.length > 0 && documents.every((document) => stateOf(document) === 'done')
  return { targets: rerun ? documents : documents.filter((document) => !['active', 'done'].includes(stateOf(document) ?? '')), rerun }
}

/* ---- 起草出来的审核点 ---- */

/** 接在现有清单后面；重名的跳过，空行去掉。 */
export function appendChecks(current: DraftCheck[], added: Check[]): { checks: DraftCheck[]; added: number; skipped: number } {
  const kept = current.filter((row) => row.name.trim() || row.requirement.trim())
  const seen = new Set(kept.map((row) => foldName(row.name)))
  const fresh = added.filter((check) => {
    const name = foldName(check.name)
    if (seen.has(name)) return false
    seen.add(name)
    return true
  })
  return {
    checks: [...kept, ...fresh.map((check) => newCheck(check.name, check.requirement ?? '', check.severity))],
    added: fresh.length,
    skipped: added.length - fresh.length,
  }
}

/** 现在写的审核点是不是自己的：换掉会丢东西（和哪份现成清单、模板都不一样）。 */
export function ownChecks(current: DraftCheck[], saved: { checks: Check[] }[]): boolean {
  const key = (checks: { name: string; requirement: string | null; severity: Severity }[]) =>
    JSON.stringify(checks.map((item) => [item.name.trim(), item.requirement?.trim() || '', item.severity]))
  const written = current.filter((row) => row.name.trim() || row.requirement.trim())
  return written.length > 0 && !saved.some((list) => key(list.checks) === key(written))
}

/** 批注只能写进 PDF 和 Word（.docx）；按存下来的原件扩展名判断。 */
export const canAnnotate = (fileName: string) => /\.(pdf|docx)$/i.test(fileName)

/** 打开一次审过的任务时的身份：当时没填的记成空，免得又按文件名补上结果里没用过的身份。 */
export const restoredLabels = (documents: { document_id: string; label: string | null }[]): Record<string, string> =>
  Object.fromEntries(documents.map((item) => [item.document_id, item.label ?? '']))

/** 换清单会不会丢东西：写了审核点或补充说明，又和哪份现成清单、模板都不一样。 */
export function unsavedDraft(draft: ReviewDraft, saved: ReviewRules[]): boolean {
  const key = (checks: { name: string; requirement: string | null; severity: Severity }[], instructions: string | null) =>
    JSON.stringify([checks.map((item) => [item.name.trim(), item.requirement?.trim() || '', item.severity]), instructions?.trim() || ''])
  const written = draft.checks.filter((row) => row.name.trim() || row.requirement.trim())
  if (!written.length && !draft.instructions.trim()) return false
  return !saved.some((list) => key(list.checks, list.instructions) === key(written, draft.instructions))
}

/** 有读不出文字的页时的一句提醒。 */
export function unreadNotice(documents: Pick<ReviewResult['documents'][number], 'document_id' | 'name' | 'unread_pages'>[], names: Record<string, string> = {}): string | null {
  const unread = documents.flatMap((item) => (item.unread_pages?.length
    ? [`${names[item.document_id] ?? item.name} 第 ${item.unread_pages.join('、')} 页`] : []))
  return unread.length ? `${unread.join('，')}没有读出文字，涉及这些页的内容请人工看。` : null
}
