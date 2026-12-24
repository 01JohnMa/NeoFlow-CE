/** 比对的结果和页面上的纯逻辑：两个位置怎么放文件、标题怎么说、筛选、页号、标框和导出。 */

export type ChangeType = 'changed' | 'added' | 'removed' | 'moved'

export interface ChangeSide {
  text: string
  context_before: string
  context_after: string
  /** 这一侧没有文字时仍有一个位置：它本该在的地方。box 是页面比例 [x0, y0, x1, y1]。 */
  places: { page: number; box: number[] | null }[]
}

export interface Change {
  type: ChangeType
  before: ChangeSide
  after: ChangeSide
  has_number: boolean
  scanned: boolean
}

export interface PunctuationChange {
  before: string
  after: string
  context_before: string
  context_after: string
  before_page: number
  after_page: number
}

export interface CompareResult {
  documents: { document_id: string; name: string; page_count: number; unread_pages?: number[] }[]
  summary: Record<ChangeType | 'punctuation', number>
  changes: Change[]
  punctuation: PunctuationChange[]
}

/* ---- 原来的、新的两个位置 ---- */

export interface Slot {
  key: string
  name: string
  documentId?: string
  status: 'uploading' | 'ready' | 'failed'
  error?: string
}

export type SlotIndex = 0 | 1
/** [原来的, 新的] */
export type Slots = [Slot | null, Slot | null]

export const SLOT_NAMES = ['原来的', '新的'] as const
export const EMPTY_SLOTS: Slots = [null, null]

/** 一次来两份就按顺序占满两个位置；只来一份放进点的那个位置。 */
export function placeInSlots(slots: Slots, incoming: Slot[], at: SlotIndex): Slots {
  if (incoming.length >= 2) return [incoming[0], incoming[1]]
  if (!incoming.length) return slots
  return at === 0 ? [incoming[0], slots[1]] : [slots[0], incoming[0]]
}

/** 按 key 改：上传途中交换过位置也改得对。 */
export function updateSlot(slots: Slots, key: string, patch: Partial<Slot>): Slots {
  return slots.map((slot) => (slot?.key === key ? { ...slot, ...patch } : slot)) as Slots
}

/** 还差什么才能开始；可以开始时返回空串。 */
export function startBlocker(slots: Slots): string {
  if (slots.some((slot) => slot?.status === 'uploading')) return '等文件传完'
  const [before, after] = slots
  if (!before?.documentId && !after?.documentId) return '先选两份文档'
  if (!before?.documentId) return '还差原来的那份'
  if (!after?.documentId) return '还差新的那份'
  return before.documentId === after.documentId ? '两边是同一份文档' : ''
}

/* ---- 结果 ---- */

export const TYPE_LABELS: Record<ChangeType | 'punctuation', string> = {
  changed: '修改', added: '新增', removed: '删除', moved: '移动', punctuation: '标点',
}

export function headline({ summary, documents }: Pick<CompareResult, 'summary' | 'documents'>): string {
  const parts = ([['changed', '修改'], ['added', '新增'], ['removed', '删除'], ['moved', '移动']] as const)
    .flatMap(([type, label]) => (summary[type] ? [`${summary[type]} 处${label}`] : []))
  const total = summary.changed + summary.added + summary.removed + summary.moved
  if (total) return `${total} 处改动：${parts.join('，')}`
  // 有页没读出来时，只能说读到的部分相同
  const same = documents.some((item) => item.unread_pages?.length) ? '读出来的内容相同' : '两份内容相同'
  return summary.punctuation ? `${same.replace('两份', '')}，只有 ${summary.punctuation} 处标点不同` : same
}

/** 列表里的一行：一处改动，或一处只差标点的地方（没有标框，只有页号）。 */
export interface Row {
  key: string
  type: ChangeType | 'punctuation'
  before: ChangeSide
  after: ChangeSide
  has_number: boolean
  scanned: boolean
}

export function compareRows(result: CompareResult): { changes: Row[]; punctuation: Row[] } {
  return {
    changes: result.changes.map((change, index) => ({ ...change, key: `c${index}` })),
    punctuation: result.punctuation.map((item, index) => {
      const side = (text: string, page: number): ChangeSide => ({
        text, context_before: item.context_before, context_after: item.context_after, places: [{ page, box: null }],
      })
      return {
        key: `p${index}`, type: 'punctuation', before: side(item.before, item.before_page), after: side(item.after, item.after_page),
        has_number: false, scanned: false,
      }
    }),
  }
}

export type CompareFilter = 'all' | 'number' | ChangeType | 'punctuation'

/** 只给出这次结果里有的几类。 */
export function filterOptions(result: CompareResult): { value: CompareFilter; label: string }[] {
  const has = (type: ChangeType) => result.changes.some((change) => change.type === type)
  const options: [CompareFilter, string, boolean][] = [
    ['all', '全部', result.changes.length > 0],
    ['number', '涉及数字', result.changes.some((change) => change.has_number)],
    ['changed', '修改', has('changed')],
    ['added', '新增', has('added')],
    ['removed', '删除', has('removed')],
    ['moved', '移动', has('moved')],
    ['punctuation', '标点', result.punctuation.length > 0],
  ]
  return options.flatMap(([value, label, shown]) => (shown ? [{ value, label }] : []))
}

export function filterRows(rows: ReturnType<typeof compareRows>, filter: CompareFilter): Row[] {
  if (filter === 'punctuation') return rows.punctuation
  if (filter === 'all') return rows.changes
  return rows.changes.filter((row) => (filter === 'number' ? row.has_number : row.type === filter))
}

/** ↑/↓、Home、End 之后应该选中第几行；别的键返回 null。 */
export function nextIndex(key: string, index: number, length: number): number | null {
  if (!length) return null
  if (key === 'ArrowDown') return Math.min(index + 1, length - 1)
  if (key === 'ArrowUp') return Math.max(index - 1, 0)
  if (key === 'Home') return 0
  if (key === 'End') return length - 1
  return null
}

function pageRange(side: ChangeSide): string {
  const pages = [...new Set(side.places.map((place) => place.page))].sort((a, b) => a - b)
  if (!pages.length) return ''
  return pages.length > 1 ? `${pages[0]}–${pages[pages.length - 1]}` : String(pages[0])
}

export function pageLabel(row: Pick<Row, 'before' | 'after'>): string {
  const before = pageRange(row.before)
  const after = pageRange(row.after)
  if (before === after || !before || !after) return `第 ${before || after} 页`
  return `第 ${before} 页 → 第 ${after} 页`
}

export const firstPage = (side: ChangeSide): number => side.places[0]?.page ?? 1

/** 这一页要标的框。undefined：这一页没有要标的；空数组：在这一页但标不出位置。 */
export function marksOn(side: ChangeSide, page: number): number[][] | undefined {
  const here = side.places.filter((place) => place.page === page)
  return here.length ? here.flatMap((place) => (place.box ? [place.box] : [])) : undefined
}

/** 一侧没有文字时，在那边的原件上说明标的是什么。 */
export function emptySideNote(row: Pick<Row, 'type'>, side: SlotIndex): string | null {
  if (row.type === 'added' && side === 0) return '原来没有这段，标的是插入位置'
  if (row.type === 'removed' && side === 1) return '新的里删掉了，标的是原来的位置'
  return null
}

export function compareTableRows(result: CompareResult): string[][] {
  const rows = compareRows(result)
  return [
    ['类型', '原来的页', '原文', '新的页', '新文', '涉及数字', '来自扫描件'],
    ...[...rows.changes, ...rows.punctuation].map((row) => {
      // 标点单看一个符号看不懂，带上前后文。
      const text = (side: ChangeSide) => (row.type === 'punctuation' ? side.context_before + side.text + side.context_after : side.text)
      return [
        TYPE_LABELS[row.type], pageRange(row.before), text(row.before), pageRange(row.after), text(row.after),
        row.has_number ? '是' : '', row.scanned ? '是' : '',
      ]
    }),
  ]
}
