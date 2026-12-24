/** 把同一模板下多份文档的抽取结果排成一张表：一个顶层字段一列。 */
import { buildResult, type ResultField } from './extractResult'
import { fieldText } from './resultExport'
import { isRecord } from './extractSchema'
import type { TemplateResultRow } from '@/services/results'
import type { ExtractSchema, ExtractSchemaUi } from '@/types/extractSchema'

export interface TemplateDefinition {
  data_schema?: ExtractSchema
  ui?: ExtractSchemaUi
}

export interface Column {
  key: string
  label: string
  numeric: boolean
}

export interface TableRow {
  id: string
  source: TemplateResultRow
  /** 逐页抽取时一份文档有多行，用它区分。 */
  section: string | null
  cells: Record<string, ResultField>
}

/** 顶层字段的 path 最后一段就是字段名（指针转义后不含斜杠）。 */
const keyOf = (field: ResultField) => field.path.slice(field.path.lastIndexOf('/') + 1)

function isNumeric(schema: ExtractSchema | undefined): boolean {
  const types = [schema?.type].flat()
  return types.includes('number') || types.includes('integer')
}

export function buildResultTable(definition: TemplateDefinition, sources: TemplateResultRow[]) {
  const schema = definition.data_schema ?? {}
  const columns = new Map<string, Column>()
  const addColumn = (field: ResultField) => {
    const key = keyOf(field)
    if (columns.has(key)) return
    const token = key.replace(/~1/g, '/').replace(/~0/g, '~')
    columns.set(key, { key, label: field.label, numeric: isNumeric(schema.properties?.[token]) })
  }
  const view = (data: unknown) => ({
    status: 'available' as const,
    origin: 'revision' as const,
    // 按文档抽取的结果是对象，逐页抽取的是数组。
    target: Array.isArray(data) ? 'per_page' as const : 'per_doc' as const,
    schema,
    schema_hash: '',
    ui: definition.ui ?? {},
  })
  // 模板声明的字段先成列，没有任何结果时表头也完整。
  buildResult({}, view({}))[0].fields.forEach(addColumn)

  const rows = sources.flatMap((source): TableRow[] => {
    const { data } = source
    const hasFields = source.status === 'completed' && (isRecord(data) || (Array.isArray(data) && data.length > 0))
    const sections = hasFields ? buildResult(data, view(data)) : [{ title: null, fields: [] }]
    return sections.map((section, index) => {
      section.fields.forEach(addColumn)
      return {
        id: `${source.job_id}:${index}`,
        source,
        section: section.title,
        cells: Object.fromEntries(section.fields.map((field) => [keyOf(field), field])),
      }
    })
  })
  return { columns: [...columns.values()], rows }
}

export function cellText(row: TableRow, key: string): string {
  const field = row.cells[key]
  return field ? fieldText(field) : ''
}

/** 本页已完成的行里全都没值的列；还没有完成的行时不算空。 */
export function emptyColumns(columns: Column[], rows: TableRow[]): Set<string> {
  const completed = rows.filter((row) => row.source.status === 'completed')
  if (!completed.length) return new Set()
  return new Set(columns.filter(({ key }) => completed.every((row) => !cellText(row, key))).map(({ key }) => key))
}

export function exportRows(
  definition: TemplateDefinition, sources: TemplateResultRow[], formatTime: (value: string) => string,
): string[][] {
  const { columns, rows } = buildResultTable(definition, sources.filter((source) => source.status === 'completed'))
  return [
    ['文件名', '抽取时间', ...columns.map((column) => column.label)],
    ...rows.map((row) => [
      row.source.document_name,
      formatTime(row.source.created_at),
      ...columns.map((column) => cellText(row, column.key)),
    ]),
  ]
}
