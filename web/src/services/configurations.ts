import { api } from './api'
import type { VerbatimProposalsResult } from '@/lib/verbatimProposals'
import type { ExtractAuthoringDefinition } from '@/types/extractSchema'
import type {
  Configuration,
  ConfigurationDefinition,
  ConfigurationRevision,
  CreateConfigurationPayload,
  UpdateConfigurationPayload,
} from '@/types'

export interface ListConfigurationsParams {
  tenant_id?: string
  project_id?: string
  status?: string
  type?: string
}

export type PublishedExtractConfiguration = Pick<Configuration, 'id' | 'name'> & { code: string }

export async function listMyPublishedExtractConfigurations(): Promise<PublishedExtractConfiguration[]> {
  const { data } = await api.get<PublishedExtractConfiguration[]>('/tenants/me/templates')
  return data
}

export async function getMyExtractConfiguration(code: string): Promise<Pick<ConfigurationDefinition, 'data_schema' | 'ui'>> {
  const { data } = await api.get<Pick<ConfigurationDefinition, 'data_schema' | 'ui'>>(
    `/tenants/me/templates/${encodeURIComponent(code)}`,
  )
  return data
}

export async function listConfigurations(
  params: ListConfigurationsParams = {},
): Promise<Configuration[]> {
  const { data } = await api.get<Configuration[]>('/admin/configurations', { params })
  return data || []
}

export async function createConfiguration(
  payload: CreateConfigurationPayload,
): Promise<Configuration> {
  const { data } = await api.post<{ success: boolean; data: Configuration }>(
    '/admin/configurations',
    payload,
  )
  return data.data
}

export async function getConfiguration(configurationId: string): Promise<Configuration> {
  const { data } = await api.get<Configuration>(`/admin/configurations/${configurationId}`)
  return data
}

export async function updateConfiguration(
  configurationId: string,
  payload: UpdateConfigurationPayload,
): Promise<Configuration> {
  const { data } = await api.put<{ success: boolean; data: Configuration }>(
    `/admin/configurations/${configurationId}`,
    payload,
  )
  return data.data
}

export async function publishConfiguration(configurationId: string): Promise<{
  configuration: Configuration
  revision: ConfigurationRevision
}> {
  const { data } = await api.post<{
    success: boolean
    data: { configuration: Configuration; revision: ConfigurationRevision }
  }>(`/admin/configurations/${configurationId}/publish`)
  return data.data
}

export async function archiveConfiguration(configurationId: string): Promise<Configuration> {
  const { data } = await api.post<{ success: boolean; data: Configuration }>(
    `/admin/configurations/${configurationId}/archive`,
  )
  return data.data
}

export interface DeleteConfigurationResult {
  configuration_id: string
  deleted: boolean
  detached_job_count: number
}

/** 删除配置；修订被历史任务引用时后端返回 409，force=true 强制删除（引用置空） */
export async function deleteConfiguration(
  configurationId: string,
  force = false,
): Promise<DeleteConfigurationResult> {
  const { data } = await api.delete<{ success: boolean; data: DeleteConfigurationResult }>(
    `/admin/configurations/${configurationId}`,
    { params: force ? { force: true } : undefined },
  )
  return data.data
}

export async function listRevisions(configurationId: string): Promise<ConfigurationRevision[]> {
  const { data } = await api.get<ConfigurationRevision[]>(
    `/admin/configurations/${configurationId}/revisions`,
  )
  return data || []
}

export async function getRevision(
  configurationId: string,
  revisionId: string,
): Promise<ConfigurationRevision> {
  const { data } = await api.get<ConfigurationRevision>(
    `/admin/configurations/${configurationId}/revisions/${revisionId}`,
  )
  return data
}

/** 逐字字段建议：规则和模型提名，再用该模板跑过的结果核对。接口直接返回结果（不包 success/data） */
export async function proposeVerbatimFields(
  definition: ExtractAuthoringDefinition,
  configurationId: string,
): Promise<VerbatimProposalsResult> {
  const { data } = await api.post<VerbatimProposalsResult>(
    '/admin/configurations/verbatim-proposals',
    { definition, configuration_id: configurationId },
    // 模型判断加上逐份核对原文，长文档多时会超过默认的一分钟。
    { params: { model: 1 }, timeout: 180000 },
  )
  return data
}
