import { useQueries, useQuery } from '@tanstack/react-query'
import { useDocumentList } from '@/hooks/useDocuments'
import { useProfile } from '@/hooks/useProfile'
import { documentsService } from '@/services/documents'
import { listConfigurations, listMyPublishedExtractConfigurations } from '@/services/configurations'
import { documentDisplayName, jobTemplateName } from '@/lib/workbench'
import type { ProcessingJob } from '@/types'

/** 任务行里要显示文档名和模板名，而不是 UUID 前缀。jobs 是当前页要显示的任务。 */
export function useJobLabels(jobs: ProcessingJob[] = []) {
  const { profile, isTenantAdmin } = useProfile()
  const tenantId = profile?.tenant_id
  const documents = useDocumentList({ page: 1, limit: 100 })
  const templates = useQuery({
    queryKey: ['workbench-templates', tenantId],
    queryFn: () => listMyPublishedExtractConfigurations(),
    enabled: !!tenantId,
  })
  const configurations = useQuery({
    queryKey: ['workbench-configurations', tenantId],
    queryFn: () => listConfigurations({ tenant_id: tenantId || undefined }),
    enabled: !!tenantId && isTenantAdmin,
  })
  const names = new Map((documents.data?.items || []).map((doc) => [doc.id, documentDisplayName(doc)]))
  // 翻到靠后的页时，文档可能不在最近的 100 份里，逐个补查。
  const missing = documents.data
    ? [...new Set(jobs.map((job) => job.document_ids?.[0]).filter((id): id is string => !!id && !names.has(id)))]
    : []
  const others = useQueries({
    queries: missing.map((id) => ({
      queryKey: ['document-status', id],
      queryFn: () => documentsService.getStatus(id),
      retry: false,
    })),
  })
  const pending = new Set<string>()
  others.forEach((query, index) => {
    const name = query.data?.display_name || query.data?.original_file_name
    if (name) names.set(missing[index], name)
    else if (query.isLoading) pending.add(missing[index])
  })
  return {
    // 名单还没取到时先留空，不然会闪一下编号
    documentName: (id?: string | null) => {
      if (!id) return '—'
      const name = names.get(id)
      if (name) return name
      return documents.isLoading || pending.has(id) ? '\u00a0' : `文档 ${id.slice(0, 8)}`
    },
    templateName: (job: ProcessingJob) => templates.isLoading || configurations.isLoading ? null : jobTemplateName(job, templates.data || [], configurations.data || []),
  }
}
