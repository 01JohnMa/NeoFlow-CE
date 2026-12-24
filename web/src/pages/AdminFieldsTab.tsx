import { ExtractSchemaEditor } from '@/components/extract/ExtractSchemaEditor'
import { useState } from 'react'
import * as configurationsApi from '@/services/configurations'
import type {
  Configuration,
  ConfigurationField,
  ConfigurationFieldPayload,
} from '@/types'
import { Button } from '@/components/ui/button'
import { EmptyState } from '@/components/ui/empty-state'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Menu } from '@/components/ui/menu'
import { SectionTitle } from '@/components/ui/panel'
import { Select } from '@/components/ui/select'
import { Modal } from '@/components/ui/modal'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import { ChevronDown, ChevronUp, MoreHorizontal, Pencil, Plus, Trash2 } from 'lucide-react'

const FIELD_TYPES: { value: ConfigurationField['field_type']; label: string }[] = [
  { value: 'text', label: '文本' },
  { value: 'date', label: '日期' },
  { value: 'number', label: '数值' },
  { value: 'boolean', label: '是 / 否' },
]

const EMPTY_FIELD: ConfigurationFieldPayload = {
  field_key: '',
  field_label: '',
  field_type: 'text',
  extraction_hint: '',
  sort_order: 0,
}

function FieldFormModal({
  open,
  initial,
  onClose,
  onSubmit,
}: {
  open: boolean
  initial?: Partial<ConfigurationFieldPayload> & { id?: string }
  onClose: () => void
  onSubmit: (data: ConfigurationFieldPayload) => Promise<void>
}) {
  const [form, setForm] = useState<ConfigurationFieldPayload>({ ...EMPTY_FIELD, ...initial })
  const [submitting, setSubmitting] = useState(false)

  const handleSubmit = async () => {
    if (!form.field_key || !form.field_label) return
    setSubmitting(true)
    try {
      await onSubmit(form)
      onClose()
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal
      open={open}
      title={initial?.id ? '编辑字段' : '新增字段'}
      confirmText="保存"
      loading={submitting}
      onClose={onClose}
      onConfirm={() => void handleSubmit()}
    >
      <div className="space-y-5">
        <Field label="名称" required><Input value={form.field_label} placeholder="例如：样品名称" onChange={(e) => setForm((f) => ({ ...f, field_label: e.target.value }))} /></Field>
        <Field label="接口字段名" hint={initial?.id ? '新增后不能改' : '程序里用的英文名'} required>
          <Input className="font-mono" value={form.field_key} placeholder="sample_name" disabled={!!initial?.id} onChange={(e) => setForm((f) => ({ ...f, field_key: e.target.value }))} />
        </Field>
        <Field label="类型"><Select options={FIELD_TYPES} value={form.field_type} onChange={(value) => setForm((f) => ({ ...f, field_type: value }))} /></Field>
        <Field label="抽取说明" hint="写明从哪里取、怎么写，也可以放一个例子"><Input value={form.extraction_hint ?? ''} onChange={(e) => setForm((f) => ({ ...f, extraction_hint: e.target.value }))} /></Field>
      </div>
    </Modal>
  )
}

function toConfigurationField(
  payload: ConfigurationFieldPayload,
  index: number,
  base?: ConfigurationField,
): ConfigurationField {
  return {
    field_key: payload.field_key,
    field_label: payload.field_label,
    field_type: payload.field_type,
    extraction_hint: payload.extraction_hint ?? '',
    sort_order: index,
    is_required: base?.is_required ?? false,
    default_value: base?.default_value ?? null,
    source_doc_type: base?.source_doc_type ?? null,
  }
}

function FlatFieldsTab({
  configuration,
  onUpdated,
}: {
  configuration: Configuration
  onUpdated: (configuration: Configuration) => void
}) {
  const fields = configuration.draft_definition?.fields ?? []
  const [modalOpen, setModalOpen] = useState(false)
  const [editIndex, setEditIndex] = useState<number | null>(null)
  const [deleteIndex, setDeleteIndex] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)

  const saveFields = async (nextFields: ConfigurationField[]) => {
    setSaving(true)
    try {
      const updated = await configurationsApi.updateConfiguration(configuration.id, {
        definition: { fields: nextFields },
      })
      onUpdated(updated)
    } finally {
      setSaving(false)
    }
  }

  const handleCreate = async (payload: ConfigurationFieldPayload) => {
    await saveFields([...fields, toConfigurationField(payload, fields.length)])
  }

  const handleUpdate = async (payload: ConfigurationFieldPayload) => {
    if (editIndex === null) return
    const next = fields.map((field, index) =>
      index === editIndex ? toConfigurationField(payload, index, field) : field,
    )
    await saveFields(next)
  }

  const handleDelete = async () => {
    if (deleteIndex === null) return
    setSaving(true)
    try {
      const next = fields
        .filter((_, index) => index !== deleteIndex)
        .map((field, index) => ({ ...field, sort_order: index }))
      const updated = await configurationsApi.updateConfiguration(configuration.id, {
        definition: { fields: next },
      })
      setDeleteIndex(null)
      onUpdated(updated)
    } finally {
      setSaving(false)
    }
  }

  const moveField = async (index: number, direction: 'up' | 'down') => {
    const swapIndex = direction === 'up' ? index - 1 : index + 1
    if (swapIndex < 0 || swapIndex >= fields.length) return
    const next = [...fields]
    ;[next[index], next[swapIndex]] = [next[swapIndex], next[index]]
    await saveFields(next.map((field, i) => ({ ...field, sort_order: i })))
  }

  const editTarget = editIndex === null ? null : fields[editIndex]
  const deleteTarget = deleteIndex === null ? null : fields[deleteIndex]

  return (
    <div className="space-y-4">
      <SectionTitle action={<Button variant="secondary" disabled={saving} onClick={() => { setEditIndex(null); setModalOpen(true) }}><Plus className="h-4 w-4" />新增字段</Button>}>{fields.length} 个字段</SectionTitle>
      {fields.length === 0 ? <EmptyState title="还没有字段" body="新增字段后，抽取时会按这里的顺序给出结果。" /> : (
        <Table>
          <THead><TH>名称</TH><TH>接口字段名</TH><TH>类型</TH><TH>抽取说明</TH><TH><span className="sr-only">操作</span></TH></THead>
          <tbody>
            {fields.map((field, idx) => (
              <TR key={`${field.field_key}-${idx}`}>
                <TD className="font-medium">{field.field_label}</TD>
                <TD muted className="font-mono text-xs">{field.field_key}</TD>
                <TD muted>{FIELD_TYPES.find((type) => type.value === field.field_type)?.label ?? field.field_type}</TD>
                <TD muted className="w-full max-w-0 truncate" title={field.extraction_hint || undefined}>{field.extraction_hint}</TD>
                <TD className="text-right">
                  <Menu
                    label={`${field.field_label} 的操作`}
                    trigger={<MoreHorizontal className="h-4 w-4" />}
                    triggerProps={{ disabled: saving }}
                    items={[
                      { label: '编辑', icon: <Pencil className="h-4 w-4" />, onSelect: () => { setEditIndex(idx); setModalOpen(true) } },
                      { label: '上移', icon: <ChevronUp className="h-4 w-4" />, disabled: idx === 0, onSelect: () => void moveField(idx, 'up') },
                      { label: '下移', icon: <ChevronDown className="h-4 w-4" />, disabled: idx === fields.length - 1, onSelect: () => void moveField(idx, 'down') },
                      null,
                      { label: '删除', icon: <Trash2 className="h-4 w-4" />, destructive: true, onSelect: () => setDeleteIndex(idx) },
                    ]}
                  />
                </TD>
              </TR>
            ))}
          </tbody>
        </Table>
      )}

      {modalOpen && (
        <FieldFormModal
          open
          initial={
            editTarget
              ? {
                  id: editTarget.field_key,
                  ...editTarget,
                  extraction_hint: editTarget.extraction_hint ?? undefined,
                }
              : undefined
          }
          onClose={() => setModalOpen(false)}
          onSubmit={editIndex === null ? handleCreate : handleUpdate}
        />
      )}

      <Modal
        open={deleteTarget !== null}
        title="删除字段"
        message={`删除「${deleteTarget?.field_label ?? ''}」，无法恢复。`}
        confirmText="删除"
        destructive
        loading={saving}
        onClose={() => setDeleteIndex(null)}
        onConfirm={handleDelete}
      />
    </div>
  )
}

export function FieldsTab({ configuration, onUpdated, onDirtyChange }: {
  configuration: Configuration
  onUpdated: (configuration: Configuration) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  if (configuration.type !== 'extract') return <FlatFieldsTab configuration={configuration} onUpdated={onUpdated} />
  return (
    <ExtractSchemaEditor
      key={configuration.id}
      configurationId={configuration.id}
      definition={configuration.draft_definition}
      readOnly={configuration.status === 'archived'}
      onDirtyChange={onDirtyChange}
      onSave={async (definition) => {
        const updated = await configurationsApi.updateConfiguration(configuration.id, { definition })
        onUpdated(updated)
      }}
    />
  )
}
