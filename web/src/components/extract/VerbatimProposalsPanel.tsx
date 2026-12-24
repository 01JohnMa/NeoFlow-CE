import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Table } from '@/components/ui/table'
import { builderType, fieldPath } from '@/lib/extractSchema'
import { getApiErrorMessage } from '@/lib/apiError'
import type { VerbatimProposal, VerbatimProposalsResult } from '@/lib/verbatimProposals'
import { proposeVerbatimFields } from '@/services/configurations'
import type { ExtractSchema, ExtractSchemaUi } from '@/types/extractSchema'

interface Props {
  configurationId: string
  schema: ExtractSchema
  ui: ExtractSchemaUi
  target: 'per_doc' | 'per_page'
  extractionStrategy: 'full_document' | 'source_page_routed' | 'agentic_source_page_routed'
  readOnly: boolean
  onAdopt: (keys: string[]) => void
}
const suggestion = (field: VerbatimProposal): string =>
  field.kind === 'marked' ? '已标' : field.check === 'insufficient' ? '结果还不够' : field.check === 'rejected' ? '不建议' : field.kind === 'disputed' ? '有分歧' : field.kind === 'verbatim' && field.propose ? '建议标' : '不建议'
const basis = (by: VerbatimProposal['by']): string =>
  by === 'lint' ? '规则' : by === 'model' ? '模型' : by === 'both' ? '规则和模型' : '—'

export function VerbatimProposalsPanel({ configurationId, schema, ui, target, extractionStrategy, readOnly, onAdopt }: Props) {
  const [result, setResult] = useState<VerbatimProposalsResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const hasTextFields = Object.values(schema.properties ?? {}).some((node) => builderType(node) === 'text')
  if (readOnly || !hasTextFields) return null
  const marked = (key: string) => schema.properties?.[key]?.['x-neoflow-verbatim'] === true
  const request = async () => {
    setLoading(true); setError('')
    try { setResult(await proposeVerbatimFields({ data_schema: schema, target, ui, extraction_strategy: extractionStrategy }, configurationId)) }
    catch (err) { setError(getApiErrorMessage(err, err instanceof Error ? err.message : '检查逐字字段失败')) } finally { setLoading(false) }
  }
  const pending = (result?.fields ?? []).filter((field) => field.propose && !marked(field.key)).map((field) => field.key)
  return (
    <div className="space-y-2 rounded-lg border border-border-default p-3" data-testid="verbatim-proposals-panel">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm text-text-secondary">逐字字段</span>
        <span className="text-xs text-text-muted">长段原文（如入排标准）可标记为逐字：模型只报起止位置，内容从原文逐字切出。检查时先挑出可能的字段，再用这个模板跑过的结果核对</span>
        <Button size="sm" variant="secondary" disabled={loading} onClick={() => void request()}>{loading ? '检查中，约半分钟…' : '检查逐字字段'}</Button>
        {pending.length > 0 && <Button size="sm" disabled={loading} onClick={() => onAdopt(pending)}>全部采纳</Button>}
      </div>
      {error && <p role="alert" className="text-xs text-error-500">{error}</p>}
      {result && <div className="rounded-lg border border-border-default">
        {result.model === 'error' && result.model_error && <p className="bg-bg-secondary px-3 py-2 text-xs text-error-500">模型判断失败：{result.model_error}，以下字段只按规则挑选。</p>}
        <Table plain className="min-w-[720px] table-fixed"><thead className="bg-bg-secondary text-text-muted"><tr>
          <th className="w-[24%] px-3 py-2">字段</th><th className="w-[12%] px-3 py-2">建议</th><th className="w-[14%] px-3 py-2">由谁挑出</th><th className="w-[38%] px-3 py-2">原因</th><th className="w-[12%] px-3 py-2">操作</th>
        </tr></thead><tbody>
          {result.fields.map((field) => (
            <tr key={field.key} className="border-t border-border-default align-top">
              <td className="px-3 py-2">
                <div className="truncate">{ui[fieldPath('', field.key)]?.label || field.label || field.key}</div>
                <div className="truncate font-mono text-xs text-text-muted">{field.key}</div>
              </td>
              <td className="px-3 py-2">{suggestion(field)}</td>
              <td className="px-3 py-2">{basis(field.by)}</td>
              <td className="px-3 py-2 text-xs text-text-muted">{field.reason}</td>
              <td className="px-3 py-2">
                {field.propose && (marked(field.key)
                  ? <span className="text-xs text-text-muted">已标</span>
                  : <Button size="sm" variant="ghost" disabled={loading} onClick={() => onAdopt([field.key])}>采纳</Button>)}
              </td>
            </tr>
          ))}
        </tbody></Table>
      </div>}
    </div>
  )
}
