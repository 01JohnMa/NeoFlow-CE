import type { ExtractConfiguration, ExtractResultResponse } from '@/services/extract'

export function resultMatchesJob(
  result: Pick<ExtractResultResponse, 'job_id'> | null | undefined,
  jobId: string | null | undefined,
): boolean {
  return !!result && !!jobId && result.job_id === jobId
}

export function selectableConfigurations(configs: ExtractConfiguration[]): ExtractConfiguration[] {
  return configs.filter((config) => config.status !== 'archived')
}

export function resolveSelectedConfigId(
  configs: ExtractConfiguration[],
  currentId: string,
): string {
  if (configs.length === 0) return ''
  return currentId && configs.some((config) => config.id === currentId)
    ? currentId
    : configs[0].id
}

export type ConfigurationDefinitionPreview =
  | { kind: 'schema'; schema: unknown }
  | { kind: 'empty' }
  | { kind: 'published-template' }

/** 配置定义预览只读 data_schema，不推导历史 fields。 */
export function configurationDefinitionPreview(
  config: Pick<ExtractConfiguration, 'draft_definition'> | null | undefined,
): ConfigurationDefinitionPreview {
  const definition = config?.draft_definition
  if (!definition) return { kind: 'published-template' }
  if (definition.data_schema !== undefined && definition.data_schema !== null) {
    return { kind: 'schema', schema: definition.data_schema }
  }
  return { kind: 'empty' }
}
