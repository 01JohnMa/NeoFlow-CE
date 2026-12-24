import { fieldPath, isRecord, orderedProperties, own, pointerToken } from './extractSchema'
import type { ExtractResultView, ExtractSchema, ExtractSchemaUi } from '../types/extractSchema'

/** 结果里的一项。path 是指向抽取结果的 JSON Pointer，来源高亮按它查。 */
export interface ResultField {
  path: string
  label: string
  /** 原文来源所在页，可能为空。 */
  pages: number[]
  content: ResultContent
}

export type ResultContent =
  | { kind: 'value'; text: string | null }
  | { kind: 'group'; fields: ResultField[] }
  | { kind: 'list'; items: ResultField[] }
  | { kind: 'table'; columns: { key: string; label: string }[]; rows: ResultField[][] }

export interface ResultSection {
  title: string | null
  fields: ResultField[]
}

/** engine.evidence_by_path → 每个路径引用到的页码。 */
export function sourcePages(engine: unknown): Map<string, number[]> {
  const pages = new Map<string, number[]>()
  if (!isRecord(engine)) return pages
  const evidence = engine.evidence_by_path ?? engine.evidence
  if (!isRecord(evidence)) return pages
  for (const [path, entry] of Object.entries(evidence)) {
    if (!isRecord(entry)) continue
    const supports = Array.isArray(entry.supports) ? entry.supports : []
    const cited = supports.flatMap((ref) => (isRecord(ref) && typeof ref.page_no === 'number' ? [ref.page_no] : []))
    if (!cited.length && typeof entry.page === 'number') cited.push(entry.page)
    if (cited.length) pages.set(path, [...new Set(cited)].sort((a, b) => a - b))
  }
  return pages
}

interface Context {
  sources: Map<string, number[]>
  ui: ExtractSchemaUi
}

const isScalar = (value: unknown) => value === null || typeof value !== 'object'

function scalarText(value: unknown): string | null {
  if (value === undefined || value === null || value === '') return null
  if (typeof value === 'boolean') return value ? '是' : '否'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

/** 声明的字段按模板顺序排在前面，结果里多出来的排在后面。 */
function fieldsOf(
  records: Record<string, unknown>[], schema: ExtractSchema | undefined, parent: string, ui: ExtractSchemaUi,
): { key: string; label: string; schema?: ExtractSchema; schemaPath: string }[] {
  const declared = schema ? orderedProperties(schema, ui, parent) : []
  const known = new Set(declared.map(([key]) => key))
  const extra = [...new Set(records.flatMap((record) => Object.keys(record)))].filter((key) => !known.has(key))
  return [...declared.map(([key]) => key), ...extra].map((key) => {
    const schemaPath = fieldPath(parent, key)
    return {
      key,
      label: ui[schemaPath]?.label || key,
      schema: schema?.properties && own(schema.properties, key) ? schema.properties[key] : undefined,
      schemaPath,
    }
  })
}

function recordFields(
  record: Record<string, unknown>, schema: ExtractSchema | undefined, schemaPath: string, path: string, context: Context,
): ResultField[] {
  return fieldsOf([record], schema, schemaPath, context.ui).map((field) => buildField(
    field.label,
    own(record, field.key) ? record[field.key] : undefined,
    field.schema,
    field.schemaPath,
    `${path}/${pointerToken(field.key)}`,
    context,
  ))
}

function buildField(
  label: string, value: unknown, schema: ExtractSchema | undefined, schemaPath: string, path: string, context: Context,
): ResultField {
  const base = { path, label, pages: context.sources.get(path) ?? [] }
  if (isRecord(value)) {
    return { ...base, content: { kind: 'group', fields: recordFields(value, schema, schemaPath, path, context) } }
  }
  if (!Array.isArray(value) || value.length === 0) {
    return { ...base, content: { kind: 'value', text: Array.isArray(value) ? null : scalarText(value) } }
  }
  const items = schema?.items
  const itemsPath = `${schemaPath}/items`
  if (value.every(isRecord)) {
    const columns = fieldsOf(value, items, itemsPath, context.ui)
    const rows = value.map((row, index) => columns.map((column) => buildField(
      column.label,
      own(row, column.key) ? row[column.key] : undefined,
      column.schema,
      column.schemaPath,
      `${path}/${index}/${pointerToken(column.key)}`,
      context,
    )))
    return { ...base, content: { kind: 'table', columns: columns.map(({ key, label }) => ({ key, label })), rows } }
  }
  return {
    ...base,
    content: {
      kind: 'list',
      items: value.map((item, index) => isScalar(item)
        ? { path: `${path}/${index}`, label: '', pages: context.sources.get(`${path}/${index}`) ?? [], content: { kind: 'value' as const, text: scalarText(item) } }
        : buildField('', item, items, itemsPath, `${path}/${index}`, context)),
    },
  }
}

export function buildResult(data: unknown, view?: ExtractResultView | null, engine?: unknown): ResultSection[] {
  const available = view?.status === 'available' ? view : null
  const context: Context = { sources: sourcePages(engine), ui: available?.ui ?? {} }
  const section = (value: unknown, path: string, title: string | null): ResultSection => ({
    title,
    fields: isRecord(value)
      ? recordFields(value, available?.schema, '', path, context)
      : [buildField('结果', value, undefined, '', path, context)],
  })
  // 逐页抽取的结果是数组，每一项各成一组。
  if (Array.isArray(data) && data.length && (available ? available.target === 'per_page' : data.every(isRecord))) {
    return data.map((item, index) => section(item, `/${index}`, `第 ${index + 1} 组`))
  }
  return [section(data, '', null)]
}

const childFields = ({ content }: ResultField): ResultField[] =>
  content.kind === 'group' ? content.fields
    : content.kind === 'list' ? content.items
      : content.kind === 'table' ? content.rows.flat() : []

/** 自身及下级中有来源页的项，按显示顺序；逐项核对就按这个顺序走。 */
export function locatableFields(fields: ResultField[]): ResultField[] {
  return fields.flatMap((field) => [...(field.pages.length ? [field] : []), ...locatableFields(childFields(field))])
}

export function findField(fields: ResultField[], path: string): ResultField | null {
  for (const field of fields) {
    if (field.path === path) return field
    const found = findField(childFields(field), path)
    if (found) return found
  }
  return null
}

/** 按路径找字段名，用于提示文字（不把路径直接给人看）。 */
export function labelForPath(sections: ResultSection[], path: string): string | null {
  return findField(sections.flatMap((section) => section.fields), path)?.label ?? null
}
