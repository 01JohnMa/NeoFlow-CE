import { useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { archiveConfiguration, createConfiguration, deleteConfiguration, listConfigurations, publishConfiguration } from '@/services/configurations'
import { useProfileStore } from '@/store/useStore'
import { usePageChrome } from '@/components/layout/pageChrome'
import { NoMatches } from '@/components/console/FilterBar'
import { ApiAlert, Forbidden, UnboundTenant } from '@/components/console/feedback'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { Badge } from '@/components/ui/badge'
import { Button, buttonClass } from '@/components/ui/button'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import { Segmented } from '@/components/ui/tabs'
import { Toolbar } from '@/components/ui/toolbar'
import { Modal } from '@/components/ui/modal'
import { Dialog } from '@/components/ui/dialog'
import { Menu } from '@/components/ui/menu'
import { confirm } from '@/components/ui/confirmStore'
import { Archive, FileText, ListChecks, MoreHorizontal, Pencil, Scissors, Tags, Trash2, Upload } from 'lucide-react'
import { CONFIGURATION_STATUS_LABELS, CONFIGURATION_TYPE_LABELS, configurationStatusTone, generateTemplateCode } from '@/lib/configuration'
import { getApiErrorDetail, getApiErrorMessage } from '@/lib/apiError'
import { formatDate } from '@/lib/utils'
import type { Configuration, ConfigurationStatus, ConfigurationType } from '@/types'

const CRUMBS = [{ label: '模板' }]
const STATUSES: { value: ConfigurationStatus | ''; label: string }[] = [
  { value: '', label: '全部' },
  { value: 'published', label: '已发布' },
  { value: 'draft', label: '草稿' },
  { value: 'archived', label: '已归档' },
]
const TYPES: { value: ConfigurationType | ''; label: string }[] = [
  { value: '', label: '全部类型' },
  { value: 'extract', label: '抽取' },
  { value: 'classify', label: '分类' },
  { value: 'split', label: '拆分' },
  { value: 'review', label: '审核' },
  { value: 'composite', label: '组合抽取' },
]

/** 规则在各自能力页里编辑的模板类型。 */
const pageKind = (configuration: Configuration) => (configuration.type === 'classify' || configuration.type === 'split' || configuration.type === 'review' ? configuration.type : null)

/** 抽取模板数字段，分类和拆分模板数类别，审核模板数审核点。 */
function itemCount(configuration: Configuration) {
  const kind = pageKind(configuration)
  if (kind === 'review') return configuration.draft_definition?.review?.checks?.length ?? 0
  if (kind) return configuration.draft_definition?.[kind]?.categories?.length ?? 0
  const schema = configuration.draft_definition?.data_schema
  if (schema && typeof schema === 'object' && schema.properties) return Object.keys(schema.properties).length
  return configuration.draft_definition?.fields?.length ?? 0
}

function templateLink(configuration: Configuration) {
  const kind = pageKind(configuration)
  return kind && configuration.code ? `/${kind}?template=${encodeURIComponent(configuration.code)}` : `/configurations/${configuration.id}`
}

export function ConfigurationsPage() {
  const navigate = useNavigate()
  const profile = useProfileStore((state) => state.profile)
  const isAdmin = profile?.role === 'tenant_admin' || profile?.role === 'super_admin'
  const client = useQueryClient()
  const [type, setType] = useState<ConfigurationType | ''>('')
  const [status, setStatus] = useState<ConfigurationStatus | ''>('')
  const [createOpen, setCreateOpen] = useState(false)
  const [form, setForm] = useState({ name: '', description: '' })
  const [error, setError] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<Configuration | null>(null)
  const actions = useMemo(() => (
    <Menu
      label="新建模板"
      triggerProps={{ variant: 'default', size: 'default', disabled: !profile?.tenant_id }}
      trigger="新建模板"
      items={[
        { label: '抽取模板：用样例草拟', icon: <FileText className="h-4 w-4" />, to: '/configurations/new/ai' },
        { label: '抽取模板：自己填字段', icon: <Pencil className="h-4 w-4" />, onSelect: () => setCreateOpen(true) },
        null,
        { label: '分类模板', icon: <Tags className="h-4 w-4" />, to: '/classify' },
        { label: '拆分模板', icon: <Scissors className="h-4 w-4" />, to: '/split' },
        { label: '审核模板', icon: <ListChecks className="h-4 w-4" />, to: '/review' },
      ]}
    />
  ), [profile?.tenant_id])
  usePageChrome('模板', CRUMBS, isAdmin ? actions : undefined)

  const list = useQuery({
    queryKey: ['configurations', profile?.tenant_id, type, status],
    queryFn: () => listConfigurations({
      tenant_id: profile?.tenant_id || undefined,
      type: type || undefined,
      status: status || undefined,
    }),
    enabled: !!profile?.tenant_id && isAdmin,
  })

  if (profile && !isAdmin) return <Forbidden />
  if (profile && !profile.tenant_id) return <UnboundTenant />

  const create = async () => {
    if (!form.name.trim() || !profile?.tenant_id) return
    setError(null)
    try {
      const created = await createConfiguration({
        tenant_id: profile.tenant_id,
        name: form.name.trim(),
        code: generateTemplateCode(),
        description: form.description.trim() || null,
        type: 'extract',
      })
      setCreateOpen(false)
      await client.invalidateQueries({ queryKey: ['configurations'] })
      navigate(`/configurations/${created.id}`)
    } catch (cause) {
      setError(getApiErrorMessage(cause, '创建失败'))
    }
  }

  // 分类、拆分和审核模板没有详情页，有任务引用时的强制删除在这里问。
  const remove = async (target: Configuration) => {
    setError(null)
    try {
      await deleteConfiguration(target.id)
    } catch (cause) {
      const detail = getApiErrorDetail(cause)
      if (!pageKind(target) || detail?.code !== 'configuration_has_job_references') {
        setError(getApiErrorMessage(cause, '删除失败。如果有任务用过它，请到模板页里强制删除'))
        return
      }
      if (!(await confirm({ title: '有任务用过这个模板', message: `${detail.job_count ?? 0} 个历史任务用过它。强制删除后无法恢复。`, confirmText: '强制删除', destructive: true }))) return
      try {
        await deleteConfiguration(target.id, true)
      } catch (forced) {
        setError(getApiErrorMessage(forced, '删除失败，请稍后重试'))
        return
      }
    }
    await list.refetch()
  }

  return (
    <div className="space-y-4">
      <Toolbar>
        <Select aria-label="模板类型" className="w-32" options={TYPES} value={type} onChange={setType} />
        <Segmented label="模板状态" options={STATUSES} value={status} onChange={setStatus} />
      </Toolbar>
      {error && <Notice tone="error">{error}</Notice>}
      {list.isError && <ApiAlert error={list.error} fallback="模板加载失败" onRetry={() => void list.refetch()} />}
      {!list.data ? (!list.isError && <RowsSkeleton />) : list.data.length === 0 ? (
        status || type
          ? <NoMatches onClear={() => { setStatus(''); setType('') }} />
          : <EmptyState title="还没有模板" body="抽取模板写明要取哪些字段，分类和拆分模板写明有哪些类别，审核模板写明要查哪些审核点。抽取模板可以拿一份样例让 AI 先拟一版。" action={<Link to="/configurations/new/ai" className={buttonClass()}>用样例草拟</Link>} />
      ) : (
        <Table>
          <THead>
            <TH>名称</TH>
            <TH className="hidden md:table-cell">类型</TH>
            <TH>状态</TH>
            <TH className="hidden text-right md:table-cell">字段、类别或审核点</TH>
            <TH className="hidden lg:table-cell">更新时间</TH>
            <TH><span className="sr-only">操作</span></TH>
          </THead>
          <tbody>
            {list.data.map((configuration) => (
              <TR key={configuration.id}>
                <TD main><Link to={templateLink(configuration)} className="block truncate hover:underline" title={configuration.name}>{configuration.name}</Link></TD>
                <TD muted className="hidden md:table-cell">{CONFIGURATION_TYPE_LABELS[configuration.type] ?? configuration.type}</TD>
                <TD><Badge tone={configurationStatusTone(configuration.status)}>{CONFIGURATION_STATUS_LABELS[configuration.status]}{configuration.current_revision_number ? `，第 ${configuration.current_revision_number} 版` : ''}</Badge></TD>
                <TD muted className="hidden text-right tabular-nums md:table-cell">{itemCount(configuration)}</TD>
                <TD muted className="hidden tabular-nums lg:table-cell">{formatDate(configuration.updated_at)}</TD>
                <TD className="text-right">
                  <Menu
                    label={`${configuration.name} 的操作`}
                    trigger={<MoreHorizontal className="h-4 w-4" />}
                    items={[
                      ...(configuration.status === 'draft' ? [{ label: '发布', icon: <Upload className="h-4 w-4" />, onSelect: () => void publishConfiguration(configuration.id).then(() => list.refetch()).catch((cause) => setError(getApiErrorMessage(cause, '发布失败，请稍后重试'))) }] : []),
                      ...(configuration.status !== 'archived' ? [{ label: '归档', icon: <Archive className="h-4 w-4" />, onSelect: () => void archiveConfiguration(configuration.id).then(() => list.refetch()).catch((cause) => setError(getApiErrorMessage(cause, '归档失败，请稍后重试'))) }] : []),
                      null,
                      { label: '删除', icon: <Trash2 className="h-4 w-4" />, destructive: true, onSelect: () => setDeleteTarget(configuration) },
                    ]}
                  />
                </TD>
              </TR>
            ))}
          </tbody>
        </Table>
      )}
      <Modal
        open={deleteTarget !== null}
        title="删除模板"
        message={deleteTarget ? `确定删除「${deleteTarget.name}」？删除后无法恢复${pageKind(deleteTarget) ? '。' : '；如果有任务用过它，需要到模板页里强制删除。'}` : undefined}
        confirmText="删除"
        destructive
        onClose={() => setDeleteTarget(null)}
        onConfirm={() => {
          const target = deleteTarget
          setDeleteTarget(null)
          if (target) void remove(target)
        }}
      />
      {createOpen && (
        <Dialog
          title="新建模板"
          onClose={() => setCreateOpen(false)}
          footer={(
            <>
              <Button variant="secondary" onClick={() => setCreateOpen(false)}>取消</Button>
              <Button type="submit" form="create-template" disabled={!form.name.trim()}>新建并填字段</Button>
            </>
          )}
        >
          <form id="create-template" className="space-y-5" onSubmit={(event) => { event.preventDefault(); void create() }}>
            <Field label="名称" required><Input value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} /></Field>
            <Field label="说明" hint="给同事看的，不影响抽取"><Input value={form.description} onChange={(event) => setForm({ ...form, description: event.target.value })} /></Field>
          </form>
        </Dialog>
      )}
    </div>
  )
}
