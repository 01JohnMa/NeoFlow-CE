import type { Configuration, ProcessingJob } from '@/types'

export type JobCapability = 'parse' | 'extract' | 'classify' | 'split' | 'review' | 'compare' | 'other'

const ACTIVE_STATUSES = new Set(['queued', 'processing', 'parsing', 'llm'])

export function jobCapability(job: ProcessingJob): JobCapability {
  const raw = job.execution_spec?.capability
  if (raw === 'parse' || raw === 'extract' || raw === 'classify' || raw === 'split' || raw === 'review' || raw === 'compare') return raw
  if (job.configuration_revision_id && raw == null) return 'other'
  return raw ? 'other' : 'parse'
}

const STAGE_LABELS: Record<string, string> = {
  queued: '排队',
  parsing: '解析中',
  llm: '模型抽取',
  completed: '完成',
  failed: '失败',
  processing: '处理中',
}

const LLM_LABELS: Partial<Record<JobCapability, string>> = { classify: '分类中', split: '拆分中', review: '审核中', compare: '比对中' }

export function stageLabel(stage: string, capability?: JobCapability): string {
  if (stage === 'llm' && capability && LLM_LABELS[capability]) return LLM_LABELS[capability]!
  return STAGE_LABELS[stage] || stage
}

export function capabilityLabel(capability: JobCapability | string): string {
  switch (capability) {
    case 'parse':
      return '解析'
    case 'extract':
      return '抽取'
    case 'classify':
      return '分类'
    case 'split':
      return '拆分'
    case 'review':
      return '审核'
    case 'compare':
      return '比对'
    default:
      return '其他'
  }
}

export function isActiveJob(job: Pick<ProcessingJob, 'status' | 'stage'>): boolean {
  return ACTIVE_STATUSES.has(job.status) || ACTIVE_STATUSES.has(job.stage)
}

export function jobDurationMs(job: ProcessingJob): number | null {
  if (!job.finished_at) return null
  const start = Date.parse(job.created_at)
  const end = Date.parse(job.finished_at)
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return null
  return end - start
}

export function formatDuration(ms: number | null): string {
  if (ms == null) return '—'
  if (ms < 1000) return '不到 1 秒'
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds} 秒`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  if (minutes < 60) return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`
  const hours = Math.floor(minutes / 60)
  const restMinutes = minutes % 60
  return restMinutes ? `${hours} 小时 ${restMinutes} 分` : `${hours} 小时`
}

export interface JobStep {
  key: string
  label: string
  state: 'done' | 'current' | 'pending'
}

/** 任务进度条：解析任务没有模型这一步；失败时不再标出"当前"步骤。 */
export function jobSteps(job: Pick<ProcessingJob, 'status' | 'stage'>, capability: JobCapability): JobStep[] {
  const keys = capability === 'extract' || capability === 'classify' || capability === 'split' || capability === 'review' || capability === 'compare' ? ['queued', 'parsing', 'llm', 'completed'] : ['queued', 'parsing', 'completed']
  const stage = job.stage || job.status
  const found = keys.indexOf(stage)
  const current = job.status === 'completed' ? keys.length : job.status === 'failed'
    ? -1
    : found >= 0 ? found : job.status === 'queued' ? 0 : 1
  return keys.map((key, index) => ({
    key,
    label: stageLabel(key, capability),
    state: index < current || current === keys.length ? 'done' : index === current ? 'current' : 'pending',
  }))
}

export function documentDisplayName(doc: { display_name?: string | null; original_file_name?: string | null; file_name?: string | null }): string {
  return doc.display_name || doc.original_file_name || doc.file_name || ''
}

/**
 * 抽取任务的模板名：按配置/修订找名称，找不到退到修订前缀；
 * 没绑定修订的是调用方自带字段。分类和拆分读提交时记下的模板名。解析任务返回 null。
 */
export function jobTemplateName(
  job: ProcessingJob,
  templates: { id: string; name: string }[],
  configurations: Configuration[] = [],
): string | null {
  const capability = jobCapability(job)
  if (capability === 'classify' || capability === 'split') {
    const template = job.execution_spec?.template as { name?: string } | null | undefined
    return template?.name || CUSTOM_RULES_LABEL
  }
  if (capability === 'review') {
    const template = job.execution_spec?.template as { name?: string } | null | undefined
    return template?.name || CUSTOM_CHECKS_LABEL
  }
  if (capability !== 'extract') return null
  const configurationId = job.configuration_id
  const configuration = (configurationId ? configurations.find((item) => item.id === configurationId) : undefined)
    || (job.configuration_revision_id ? configurations.find((item) => item.current_revision_id === job.configuration_revision_id) : undefined)
  const template = configurationId ? templates.find((item) => item.id === configurationId) : undefined
  return configuration?.name || template?.name
    || (job.configuration_revision_id ? `修订 ${job.configuration_revision_id.slice(0, 8)}` : CUSTOM_FIELDS_LABEL)
}

export const CUSTOM_FIELDS_LABEL = '自定义字段'
export const CUSTOM_RULES_LABEL = '自定义类别'
export const CUSTOM_CHECKS_LABEL = '自定义审核点'

/** 一次任务有几份文档时，在第一份的名字后面写明。 */
export function moreDocumentsText(job: Pick<ProcessingJob, 'document_ids'>): string {
  const count = job.document_ids?.length ?? 0
  return count > 1 ? ` 等 ${count} 份` : ''
}
