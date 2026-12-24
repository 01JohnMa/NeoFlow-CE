import { Fragment, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { Download } from 'lucide-react'
import { Menu } from '@/components/ui/menu'
import { EvidenceValue, PageChip } from '@/components/ui/evidence'
import { Table, TH, THead } from '@/components/ui/table'
import { Segmented } from '@/components/ui/tabs'
import { toast } from '@/components/ui/toastStore'
import { buildResult, locatableFields, type ResultField, type ResultSection } from '@/lib/extractResult'
import { downloadText, fieldPages, fieldText, toCsv, toTsv } from '@/lib/resultExport'
import { cn } from '@/lib/utils'
import type { ExtractResultView as ResultView } from '@/types/extractSchema'

export interface ExtractResultViewProps {
  data: unknown
  view?: ResultView | null
  engine?: unknown
  /** 导出文件用的名字，一般是文档名。 */
  fileName: string
  /** 点值或页码时定位到原文；不给则来源只读。 */
  onLocate?: (field: ResultField, page: number) => void
  activePath?: string | null
}

type Locate = Pick<ExtractResultViewProps, 'onLocate' | 'activePath'>

const MODES = [{ value: 'fields', label: '字段' }, { value: 'json', label: 'JSON' }] as const

function Chips({ field, onLocate }: { field: ResultField } & Locate) {
  return (
    <span className="inline-flex flex-wrap justify-end gap-1">
      {field.pages.map((page) => <PageChip key={page} page={page} of={field.label} onClick={onLocate && (() => onLocate(field, page))} />)}
    </span>
  )
}

function Value({ field, onLocate, activePath }: { field: ResultField } & Locate) {
  if (field.content.kind !== 'value' || field.content.text === null) return <span className="text-text-muted">未找到</span>
  return (
    <EvidenceValue
      text={field.content.text}
      path={field.path}
      active={activePath === field.path}
      onClick={onLocate && field.pages.length ? () => onLocate(field, field.pages[0]) : undefined}
    />
  )
}

const LABEL_CELL = 'break-words py-2 pr-3 align-top font-normal text-text-secondary'

function Rows({ field, depth, ...locate }: { field: ResultField; depth: number } & Locate) {
  const indent = { paddingLeft: 8 + depth * 16 }
  const active = (path: string) => locate.activePath === path && 'bg-evidence'
  const { content } = field

  if (content.kind === 'value') {
    return (
      <tr className={cn('border-t border-border-default', active(field.path))}>
        <th scope="row" className={LABEL_CELL} style={indent}>{field.label}</th>
        <td className="px-3 py-2 align-top"><Value field={field} {...locate} /></td>
        <td className="px-3 py-1.5 text-right align-top"><Chips field={field} {...locate} /></td>
      </tr>
    )
  }

  // 纯值列表：每项一行，来源和它自己的值对齐。
  if (content.kind === 'list' && content.items.every((item) => item.content.kind === 'value')) {
    return (
      <>
        {content.items.map((item, index) => (
          <tr key={item.path} className={cn(index === 0 && 'border-t border-border-default', active(item.path))}>
            {index === 0 && (
              <th scope="rowgroup" rowSpan={content.items.length} className={LABEL_CELL} style={indent}>
                {field.label}
                {field.pages.length > 0 && <span className="mt-1 block"><Chips field={field} {...locate} /></span>}
              </th>
            )}
            <td className="px-3 py-1.5 align-top">
              <span className="flex gap-2"><span aria-hidden="true" className="text-text-muted">{index + 1}.</span><Value field={item} {...locate} /></span>
            </td>
            <td className="px-3 py-1.5 text-right align-top"><Chips field={item} {...locate} /></td>
          </tr>
        ))}
      </>
    )
  }

  const heading = (
    <tr className="border-t border-border-default bg-bg-secondary">
      <th scope="rowgroup" colSpan={2} className="px-3 py-1.5 text-left font-medium" style={indent}>{field.label}</th>
      <td className="px-3 py-1 text-right"><Chips field={field} {...locate} /></td>
    </tr>
  )

  if (content.kind === 'table') {
    return (
      <>
        {heading}
        <tr>
          <td colSpan={3} className="p-0">
              <Table plain className="text-xs">
                <thead className="text-text-muted">
                  <tr>{content.columns.map((column) => <th key={column.key} scope="col" className="min-w-[96px] border-t border-border-default px-3 py-1.5 font-medium">{column.label}</th>)}</tr>
                </thead>
                <tbody>
                  {content.rows.map((row, index) => (
                    <tr key={index} className="border-t border-border-default">
                      {row.map((cell) => (
                        <td key={cell.path} className={cn('px-3 py-1.5 align-top', active(cell.path))}>
                          {cell.content.kind === 'value' ? <Value field={cell} {...locate} /> : <Nested field={cell} {...locate} />}
                          {cell.pages.length > 0 && <span className="mt-1 block"><Chips field={cell} {...locate} /></span>}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </Table>
          </td>
        </tr>
      </>
    )
  }

  const children = content.kind === 'group' ? content.fields
    : content.items.map((item, index) => ({ ...item, label: `第 ${index + 1} 项` }))
  return (
    <>
      {heading}
      {children.map((child) => <Rows key={child.path} field={child} depth={depth + 1} {...locate} />)}
    </>
  )
}

/** 表格单元格里再嵌套的值：按“名称：值”逐行列出。 */
function Nested({ field, ...locate }: { field: ResultField } & Locate) {
  const { content } = field
  const children = content.kind === 'group' ? content.fields
    : content.kind === 'list' ? content.items
      : content.kind === 'table' ? content.rows.flat() : []
  return (
    <ul className="space-y-1">
      {children.map((child) => (
        <li key={child.path}>
          {child.label && <span className="text-text-muted">{child.label}：</span>}
          {child.content.kind === 'value' ? <Value field={child} {...locate} /> : <Nested field={child} {...locate} />}
          {child.pages.length > 0 && <span className="ml-1"><Chips field={child} {...locate} /></span>}
        </li>
      ))}
    </ul>
  )
}

function exportRows(sections: ResultSection[]): string[][] {
  const grouped = sections.length > 1
  return [
    [...(grouped ? ['分组'] : []), '字段', '值', '来源页'],
    ...sections.flatMap((section) => section.fields.map((field) => [
      ...(grouped ? [section.title ?? ''] : []), field.label, fieldText(field), fieldPages(field).join('、'),
    ])),
  ]
}

export function ExtractResultView({ data, view, engine, fileName, onLocate, activePath }: ExtractResultViewProps) {
  const [mode, setMode] = useState<'fields' | 'json'>('fields')
  const root = useRef<HTMLDivElement>(null)
  // 有值的按模板顺序在前，没找到的收在最后，核对时不用在空行里跳着看。
  const sections = useMemo(() => buildResult(data, view, engine), [data, view, engine])
  const split = useMemo(() => sections.map((section) => ({
    title: section.title,
    found: section.fields.filter((field) => fieldText(field) !== ''),
    missing: section.fields.filter((field) => fieldText(field) === ''),
  })), [sections])
  const steps = useMemo(() => locatableFields(split.flatMap((section) => section.found)), [split])
  const total = sections.reduce((sum, section) => sum + section.fields.length, 0)
  const found = split.reduce((sum, section) => sum + section.found.length, 0)
  const json = () => JSON.stringify(data, null, 2)
  const baseName = fileName.replace(/\.[^.]+$/, '') || '抽取结果'

  const copy = (text: string) => {
    void navigator.clipboard.writeText(text).then(() => toast('已复制'), () => toast('复制失败，请改用下载'))
  }

  const step = (event: KeyboardEvent) => {
    if (!onLocate || !steps.length || (event.key !== 'ArrowDown' && event.key !== 'ArrowUp')) return
    event.preventDefault()
    const current = steps.findIndex((field) => field.path === activePath)
    const next = event.key === 'ArrowDown' ? Math.min(current + 1, steps.length - 1) : Math.max(current - 1, 0)
    onLocate(steps[next], steps[next].pages[0])
    const target = root.current?.querySelector<HTMLElement>(`[data-path="${CSS.escape(steps[next].path)}"]`)
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: 'nearest' })
  }

  return (
    <div ref={root} className="space-y-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm">
        <div>
          <p className="font-medium">{total} 个字段，找到 {found} 个</p>
          {onLocate && steps.length > 0 && mode === 'fields' && <p className="hidden text-xs text-text-muted md:block">点一个值看原文，再按 ↑ ↓ 逐项核对</p>}
        </div>
        <div className="ml-auto flex items-center gap-2">
          <Segmented label="显示方式" options={MODES} value={mode} onChange={setMode} />
          <Menu
            label="导出结果"
            trigger={<><Download className="h-4 w-4" />导出</>}
            triggerProps={{ variant: 'secondary', size: 'default' }}
            items={[
              { label: '复制为表格', onSelect: () => copy(toTsv(exportRows(sections))) },
              { label: '下载 CSV（可用 Excel 打开）', onSelect: () => downloadText(`${baseName}.csv`, toCsv(exportRows(sections)), 'text/csv') },
              { label: '复制 JSON', onSelect: () => copy(json()) },
              { label: '下载 JSON', onSelect: () => downloadText(`${baseName}.json`, json(), 'application/json') },
            ]}
          />
        </div>
      </div>
      {mode === 'json' ? (
        <pre className="whitespace-pre-wrap break-words rounded bg-bg-secondary p-4 font-mono text-xs">{json()}</pre>
      ) : split.map((section, index) => (
        <Fragment key={index}>
          {section.title && <h3 className="text-base font-semibold">{section.title}</h3>}
          {section.found.length > 0 && (
            <div onKeyDown={step}>
              <Table className="table-fixed border-b border-border-default">
                <THead>
                  <TH className="w-[30%]">字段</TH>
                  <TH>值</TH>
                  <TH className="w-20 text-right md:w-24">来源页</TH>
                </THead>
                <tbody>
                  {section.found.map((field) => <Rows key={field.path} field={field} depth={0} onLocate={onLocate} activePath={activePath} />)}
                </tbody>
              </Table>
            </div>
          )}
          {section.missing.length > 0 && (
            <div className="text-sm">
              <h4 className="font-medium">原文里没找到的 {section.missing.length} 个</h4>
              <p className="mt-1 text-text-secondary">{section.missing.map((field) => field.label).join('、')}</p>
            </div>
          )}
          {section.found.length === 0 && section.missing.length === 0 && <p className="py-6 text-center text-sm text-text-muted">没有抽取到内容。</p>}
        </Fragment>
      ))}
    </div>
  )
}
