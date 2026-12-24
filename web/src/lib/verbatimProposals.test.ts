import { describe, expect, it } from 'vitest'
import { schemaAt } from './extractSchema'
import { adoptProposals } from './verbatimProposals'
import type { SchemaDraft } from './extractInlineDraft'

const draft: SchemaDraft = {
  schema: { type: 'object', properties: {
    inclusion_criteria: { type: 'string', description: '入选标准' },
    trial_name: { type: 'string' },
    subject_count: { type: 'number' },
    arm: { type: 'object', properties: { name: { type: 'string' } }, additionalProperties: false },
  }, additionalProperties: false },
  ui: { '/properties/inclusion_criteria': { label: '入选标准', order: 0 }, '/properties/arm': { label: '试验组', order: 3 } },
}

describe('verbatim proposals', () => {
  it('marks top-level text fields once and skips everything else without mutating the input', () => {
    const before = JSON.stringify(draft)
    const result = adoptProposals(draft, ['inclusion_criteria', 'missing', 'name', 'subject_count', 'inclusion_criteria'])
    expect(result.adopted).toEqual(['inclusion_criteria'])
    expect(result.skipped).toEqual(['missing', 'name', 'subject_count'])
    expect(schemaAt(result.draft.schema, '/properties/inclusion_criteria')).toEqual({ type: 'string', description: '入选标准', 'x-neoflow-verbatim': true })
    expect(schemaAt(result.draft.schema, '/properties/arm/properties/name')['x-neoflow-verbatim']).toBeUndefined()
    expect(result.draft.ui['/properties/inclusion_criteria']).toEqual({ label: '入选标准', order: 0 })
    expect(JSON.stringify(draft)).toBe(before)
  })
})
