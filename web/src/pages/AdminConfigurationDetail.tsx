import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, Navigate, useNavigate, useParams } from 'react-router-dom'
import * as configurationsApi from '@/services/configurations'
import type { Configuration, ConfigurationRevision } from '@/types'
import { useProfileStore } from '@/store/useStore'
import { Button, buttonClass } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { confirm } from '@/components/ui/confirmStore'
import { DescriptionList } from '@/components/ui/description-list'
import { RowsSkeleton } from '@/components/ui/empty-state'
import { Menu } from '@/components/ui/menu'
import { Modal } from '@/components/ui/modal'
import { Notice } from '@/components/ui/notice'
import { SectionTitle } from '@/components/ui/panel'
import { Select } from '@/components/ui/select'
import { Tabs } from '@/components/ui/tabs'
import { Archive, MoreHorizontal, Trash2 } from 'lucide-react'
import { cn, formatDate } from '@/lib/utils'
import { alignLines } from '@/lib/revisionDiff'
import { fieldPath, orderedProperties } from '@/lib/extractSchema'
import { usePageChrome } from '@/components/layout/pageChrome'
import { getApiErrorDetail } from '@/lib/apiError'
import {
  CONFIGURATION_STATUS_LABELS,
  configurationStatusTone,
} from '@/lib/configuration'
import { FieldsTab } from './AdminFieldsTab'
import { RevisionsTab } from './AdminRevisionsTab'

const LEAVE = { title: '字段还没保存', message: '离开后，这次的修改会丢失。', confirmText: '不保存，离开', destructive: true }

type Tab = 'overview' | 'fields' | 'revisions'

export function ConfigurationDetail({
  configurationId,
  onBack,
  onChanged,
}: {
  configurationId: string
  onBack: () => void
  onChanged?: () => void
}) {
  const navigate = useNavigate()
  const [configuration, setConfiguration] = useState<Configuration | null>(null)
  const [revisions, setRevisions] = useState<ConfigurationRevision[]>([])
  const [loading, setLoading] = useState(true)
  const [revisionsLoading, setRevisionsLoading] = useState(false)
  const [activeTab, setActiveTab] = useState<Tab>('overview')
  const [diffLeft, setDiffLeft] = useState('')
  const [diffRight, setDiffRight] = useState('')
  const [actionLoading, setActionLoading] = useState<string | null>(null)
  const [confirmArchive, setConfirmArchive] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [forceDeleteJobCount, setForceDeleteJobCount] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [editorDirty, setEditorDirty] = useState(false)
  const title = configuration?.name ?? '模板'

  const handleDelete = async (force: boolean) => {
    setActionLoading('delete')
    setError(null)
    try {
      await configurationsApi.deleteConfiguration(configurationId, force)
      setConfirmDelete(false)
      setForceDeleteJobCount(null)
      onChanged?.()
      onBack()
    } catch (e) {
      const detail = getApiErrorDetail(e)
      if (detail && typeof detail === 'object' && detail.code === 'configuration_has_job_references') {
        setForceDeleteJobCount(detail.job_count ?? 0)
      } else {
        setError(e instanceof Error ? e.message : '删除失败')
      }
    } finally {
      setActionLoading(null)
    }
  }

  const loadRevisions = useCallback(async () => {
    setRevisionsLoading(true)
    try {
      setRevisions(await configurationsApi.listRevisions(configurationId))
    } finally {
      setRevisionsLoading(false)
    }
  }, [configurationId])

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [detail] = await Promise.all([
        configurationsApi.getConfiguration(configurationId),
        loadRevisions(),
      ])
      setConfiguration(detail)
    } catch (e) {
      setError(e instanceof Error ? e.message : '模板加载失败')
    } finally {
      setLoading(false)
    }
  }, [configurationId, loadRevisions])

  useEffect(() => {
    load()
  }, [load])

  const handleUpdated = useCallback(
    (updated: Configuration) => {
      setConfiguration((prev) => ({
        ...updated,
        current_revision: updated.current_revision ?? prev?.current_revision ?? null,
      }))
      void loadRevisions()
      onChanged?.()
    },
    [loadRevisions, onChanged],
  )

  const handlePublish = useCallback(async () => {
    setActionLoading('publish')
    setError(null)
    try {
      await configurationsApi.publishConfiguration(configurationId)
      await load()
      onChanged?.()
    } catch (e) {
      setError(e instanceof Error ? e.message : '发布失败')
    } finally {
      setActionLoading(null)
    }
  }, [configurationId, load, onChanged])

  const status = configuration?.status
  const code = configuration?.code
  const crumbs = useMemo(() => [{ label: '模板', to: '/configurations' }, { label: title }], [title])
  const actions = useMemo(() => status && (
    <>
      <Menu
        label="模板操作"
        trigger={<MoreHorizontal className="h-4 w-4" />}
        triggerProps={{ variant: 'secondary', size: 'icon', disabled: actionLoading !== null }}
        items={[
          ...(status !== 'archived' ? [{ label: '归档', icon: <Archive className="h-4 w-4" />, disabled: editorDirty, onSelect: () => setConfirmArchive(true) }] : []),
          { label: '删除', icon: <Trash2 className="h-4 w-4" />, destructive: true, onSelect: () => setConfirmDelete(true) },
        ]}
      />
      {status === 'published' && code && <Link to={`/extract?template=${encodeURIComponent(code)}`} className={buttonClass()}>用它抽取</Link>}
      {status === 'draft' && (
        <Button disabled={actionLoading !== null || editorDirty} title={editorDirty ? '先保存字段，再发布' : undefined} loading={actionLoading === 'publish'} onClick={() => void handlePublish()}>发布</Button>
      )}
    </>
  ), [status, code, actionLoading, editorDirty, handlePublish])
  usePageChrome(title, crumbs, actions)

  // 字段改了还没保存时，点任何站内链接都先问一句。
  useEffect(() => {
    if (!editorDirty) return
    const guard = (event: MouseEvent) => {
      const href = event.target instanceof Element ? event.target.closest('a[href]')?.getAttribute('href') : null
      if (!href || event.metaKey || event.ctrlKey || event.button !== 0) return
      event.preventDefault()
      event.stopPropagation()
      void confirm(LEAVE).then((ok) => { if (ok) navigate(href) })
    }
    document.addEventListener('click', guard, true)
    return () => document.removeEventListener('click', guard, true)
  }, [editorDirty, navigate])

  const switchTab = async (next: Tab) => {
    if (next === activeTab || (editorDirty && !(await confirm(LEAVE)))) return
    setEditorDirty(false)
    setActiveTab(next)
  }

  const handleArchive = async () => {
    setActionLoading('archive')
    setError(null)
    try {
      const updated = await configurationsApi.archiveConfiguration(configurationId)
      setConfiguration((prev) => ({ ...updated, current_revision: prev?.current_revision ?? null }))
      setConfirmArchive(false)
      onChanged?.()
    } catch (e) {
      setError(e instanceof Error ? e.message : '归档失败')
    } finally {
      setActionLoading(null)
    }
  }

  if (loading) return <RowsSkeleton />
  if (!configuration) return <Notice tone="error">{error ?? '这个模板不存在，可能已经删除。'}</Notice>
  // 分类、拆分和审核模板在各自的能力页里改。
  if (configuration.type === 'classify' || configuration.type === 'split' || configuration.type === 'review') {
    return <Navigate to={configuration.code ? `/${configuration.type}?template=${encodeURIComponent(configuration.code)}` : `/${configuration.type}`} replace />
  }

  const definition = configuration.draft_definition
  const fieldLabels = definition?.data_schema
    ? orderedProperties(definition.data_schema, definition.ui ?? {}).map(([key]) => definition.ui?.[fieldPath('', key)]?.label || key)
    : (definition?.fields ?? []).map((field) => field.field_label || field.field_key)
  const hasUnpublishedChanges =
    configuration.status === 'draft' && Boolean(configuration.current_revision_id)

  const tabs: { value: Tab; label: string }[] = [
    { value: 'overview', label: '概览' },
    { value: 'fields', label: `字段（${fieldLabels.length}）` },
    { value: 'revisions', label: `版本（${revisions.length}）` },
  ]
  const revisionOptions = revisions.map((revision) => ({ value: revision.id, label: `第 ${revision.revision_number} 版` }))
  const leftRevision = revisions.find((item) => item.id === diffLeft) ?? revisions[1]
  const rightRevision = revisions.find((item) => item.id === diffRight) ?? revisions[0]
  const diffRows = leftRevision && rightRevision
    ? alignLines(JSON.stringify(leftRevision.definition ?? {}, null, 2), JSON.stringify(rightRevision.definition ?? {}, null, 2))
    : []

  return (
    <div className="space-y-5">
      <div className="space-y-1 text-sm">
        <p className="flex flex-wrap items-center gap-3 text-text-secondary">
          <Badge tone={configurationStatusTone(configuration.status)}>{CONFIGURATION_STATUS_LABELS[configuration.status]}</Badge>
          <span>{configuration.current_revision ? `第 ${configuration.current_revision.revision_number} 版` : '还没有发布过'}，更新于 {formatDate(configuration.updated_at)}</span>
        </p>
        {configuration.description && <p className="max-w-3xl text-text-secondary">{configuration.description}</p>}
      </div>

      {hasUnpublishedChanges && <Notice tone="warning">有还没发布的修改。发布后会成为新的一版，之后的抽取按新版执行。</Notice>}
      {configuration.status === 'archived' && <Notice>模板已归档，不能再修改。</Notice>}
      {error && <Notice tone="error">{error}</Notice>}

      <Tabs label="模板内容" options={tabs} value={activeTab} onChange={(next) => void switchTab(next)} />

      {activeTab === 'overview' && (
        <DescriptionList
          className="max-w-3xl"
          items={[
            { term: '字段', value: fieldLabels.length ? fieldLabels.join('、') : '还没有字段' },
            { term: '结果形式', value: definition?.target === 'per_page' ? '每页一份结果' : '每份文档一份结果' },
            { term: '抽取模式', value: definition?.extraction_strategy === 'agentic_source_page_routed' ? 'Agentic Plus' : definition?.extraction_strategy === 'source_page_routed' ? 'Agentic' : 'Normal' },
            { term: '整体说明', value: definition?.data_schema?.description },
          ]}
        />
      )}
      {activeTab === 'fields' && <FieldsTab configuration={configuration} onUpdated={handleUpdated} onDirtyChange={setEditorDirty} />}
      {activeTab === 'revisions' && (
        <div className="max-w-5xl space-y-8">
          <RevisionsTab revisions={revisions} currentRevisionId={configuration.current_revision_id} loading={revisionsLoading} />
          {leftRevision && rightRevision && revisions.length >= 2 && (
            <section className="space-y-3">
              <SectionTitle>对比两个版本</SectionTitle>
              <div className="flex gap-2">
                <Select aria-label="左侧版本" className="w-36" options={revisionOptions} value={leftRevision.id} onChange={setDiffLeft} />
                <Select aria-label="右侧版本" className="w-36" options={revisionOptions} value={rightRevision.id} onChange={setDiffRight} />
              </div>
              <div className="grid max-h-96 grid-cols-2 overflow-auto rounded bg-bg-secondary font-mono text-xs">
                {diffRows.map((row, index) => (
                  <div key={index} className="contents">
                    <pre className={cn('border-r border-border-default px-3 py-0.5', row.changed && 'bg-error-500/10')}>{row.left ?? ''}</pre>
                    <pre className={cn('px-3 py-0.5', row.changed && 'bg-primary-500/10')}>{row.right ?? ''}</pre>
                  </div>
                ))}
              </div>
            </section>
          )}
        </div>
      )}

      <Modal
        open={confirmArchive}
        title="归档模板"
        message={`归档「${configuration.name}」后不能再修改或发布，已有的版本和结果都保留。`}
        confirmText="归档"
        loading={actionLoading === 'archive'}
        onClose={() => setConfirmArchive(false)}
        onConfirm={() => void handleArchive()}
      />
      <Modal
        open={confirmDelete && forceDeleteJobCount === null}
        title="删除模板"
        message={`删除「${configuration.name}」和它的全部版本，无法恢复。`}
        confirmText="删除"
        destructive
        loading={actionLoading === 'delete'}
        onClose={() => setConfirmDelete(false)}
        onConfirm={() => void handleDelete(false)}
      />
      <Modal
        open={forceDeleteJobCount !== null}
        title="有任务用过这个模板"
        message={`${forceDeleteJobCount ?? 0} 个历史任务用过它。强制删除后，这些任务查不到当时的字段设置，无法恢复。`}
        confirmText="强制删除"
        destructive
        loading={actionLoading === 'delete'}
        onClose={() => setForceDeleteJobCount(null)}
        onConfirm={() => void handleDelete(true)}
      />
    </div>
  )
}

export function AdminConfigurationDetailPage() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const { profile } = useProfileStore()
  const isTenantAdmin =
    profile?.role === 'tenant_admin' || profile?.role === 'super_admin'

  useEffect(() => {
    if (profile && !isTenantAdmin) {
      navigate('/', { replace: true })
    }
  }, [profile, isTenantAdmin, navigate])

  if (!profile || !id) return <RowsSkeleton />

  return (
    <ConfigurationDetail
      configurationId={id}
      onBack={() => navigate('/configurations')}
    />
  )
}
