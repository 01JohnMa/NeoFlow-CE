import { builderType, isRecord, own } from './extractSchema'
import { setVerbatim, type SchemaDraft } from './extractInlineDraft'

export type VerbatimProposalKind = 'marked' | 'normalized' | 'reasoned' | 'short' | 'verbatim' | 'unsure' | 'disputed'
export type VerbatimProposalBy = 'none' | 'lint' | 'model' | 'both'

export interface VerbatimProposal {
  key: string
  label: string
  type: string
  kind: VerbatimProposalKind
  propose: boolean
  by: VerbatimProposalBy
  reason: string
  /** 拿这个模板跑过的真实结果核对的结论；没被提名的字段不核对。 */
  check?: 'confirmed' | 'rejected' | 'insufficient'
}

export interface VerbatimProposalsResult {
  model: 'off' | 'ok' | 'error'
  model_error: string | null
  fields: VerbatimProposal[]
}

/** 把建议逐个标到草稿上：只标顶层文本字段，其余（不存在、嵌套、非文本）跳过，重复 key 只处理一次。 */
export function adoptProposals(draft: SchemaDraft, keys: string[]): { draft: SchemaDraft; adopted: string[]; skipped: string[] } {
  const adopted: string[] = []
  const skipped: string[] = []
  const seen = new Set<string>()
  let current = draft
  for (const key of keys) {
    if (seen.has(key)) continue
    seen.add(key)
    const properties = current.schema.properties ?? {}
    const field = own(properties, key) ? properties[key] : undefined
    if (isRecord(field) && builderType(field) === 'text') {
      current = setVerbatim(current, '', key, true)
      adopted.push(key)
    } else skipped.push(key)
  }
  return { draft: current, adopted, skipped }
}
