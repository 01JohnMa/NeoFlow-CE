import { Fragment, useEffect, useId, useRef, useState } from 'react'
import type { KeyboardEvent, ReactNode } from 'react'
import { ChevronDown, ChevronRight, MoreHorizontal } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { confirm } from '@/components/ui/confirmStore'
import { CONTROL } from '@/components/ui/control'
import { Field } from '@/components/ui/field'
import { Input, SearchInput } from '@/components/ui/input'
import { Menu } from '@/components/ui/menu'
import { Notice } from '@/components/ui/notice'
import { Select } from '@/components/ui/select'
import { Table } from '@/components/ui/table'
import { Segmented } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toastStore'
import {
  BUILDER_TYPES, builderIssue, builderType, fieldPath, isRecord, moveField,
  orderedProperties, parseSchemaJson, pruneUi, removeField, schemaAt, upsertField,
  type BuilderType,
} from '@/lib/extractSchema'
import {
  changeFieldType, childObject, enumOptions, inlineErrors, insertField, inside, materializeDraft,
  objectPath, setVerbatim, type InlineBuffers, type InlineError,
} from '@/lib/extractInlineDraft'
import { adoptProposals } from '@/lib/verbatimProposals'
import type { ExtractAuthoringDefinition, ExtractSchema, ExtractSchemaUi } from '@/types/extractSchema'
import { VerbatimProposalsPanel } from './VerbatimProposalsPanel'

interface Props {
  configurationId: string
  definition: { data_schema?: unknown; ui?: unknown; target?: unknown; extraction_strategy?: unknown }
  readOnly?: boolean
  onSave: (definition: ExtractAuthoringDefinition) => Promise<void>
  onDirtyChange?: (dirty: boolean) => void
}
interface Draft {
  schema: ExtractSchema | null
  ui: ExtractSchemaUi
  target: 'per_doc' | 'per_page'
  extraction_strategy: 'full_document' | 'source_page_routed' | 'agentic_source_page_routed'
  buffers: InlineBuffers
}
const control = `${CONTROL} px-3 py-1.5`
const cellControl = `${control} !border-transparent !bg-transparent !px-2 hover:!border-border-strong`
const TARGETS = [{ value: 'per_doc', label: '每份文档一份结果' }, { value: 'per_page', label: '每页一份结果' }] as const
const STRATEGIES = [{ value: 'full_document', label: 'Normal' }, { value: 'source_page_routed', label: 'Agentic' }, { value: 'agentic_source_page_routed', label: 'Agentic Plus' }] as const
const STRATEGY_HINTS = {
  full_document: '固定流程，最快。',
  source_page_routed: '模型可以在原文里查找和细读，比 Agentic Plus 快。',
  agentic_source_page_routed: '固定开启模型思考，原文放不下时再查找，耗时明显更长。',
}
const EDIT_MODES = [{ value: 'builder', label: '表格' }, { value: 'json', label: 'JSON' }] as const
const KIND_OPTIONS = Object.entries(BUILDER_TYPES).map(([value, label]) => ({ value: value as BuilderType, label }))
const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T

function initialDraft(definition: Props['definition']): Draft {
  return {
    schema: isRecord(definition.data_schema) ? clone(definition.data_schema) as ExtractSchema : null,
    ui: isRecord(definition.ui) ? clone(definition.ui) as ExtractSchemaUi : {},
    target: definition.target === 'per_page' ? 'per_page' : 'per_doc', buffers: {},
    extraction_strategy: definition.extraction_strategy === 'agentic_source_page_routed' ? 'agentic_source_page_routed' : definition.extraction_strategy === 'source_page_routed' ? 'source_page_routed' : 'full_document',
  }
}
function issue(schema: ExtractSchema | null): string | null {
  if (!schema) return '这个模板是旧格式，不能在这里编辑，请新建模板。'
  try { return builderIssue(schema) } catch { return '字段定义的结构不对，请在这里改正。' }
}
function errorText(error: unknown): string {
  const response = (error as { response?: { data?: { detail?: unknown; error?: unknown } } })?.response?.data
  const detail = response?.detail ?? response?.error
  return typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : error instanceof Error ? error.message : '保存失败'
}
function finishSingleLine(event: KeyboardEvent<HTMLInputElement>): void {
  if (event.key === 'Enter' && !event.nativeEvent.isComposing && event.keyCode !== 229) {
    event.preventDefault(); event.currentTarget.blur()
  }
}

export function ExtractSchemaEditor({ configurationId, definition, readOnly = false, onSave, onDirtyChange }: Props) {
  const [draft, setDraft] = useState(() => initialDraft(definition))
  const live = useRef(draft)
  const baseline = useRef(draft)
  const [mode, setMode] = useState<'builder' | 'json'>(() => issue(draft.schema) ? 'json' : 'builder')
  const [raw, setRaw] = useState(() => JSON.stringify(draft.schema, null, 2))
  const rawRef = useRef(raw)
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const savingRef = useRef(false)
  const [error, setError] = useState('')
  const [query, setQuery] = useState('')
  const [pinned, setPinned] = useState<string | null>(null)
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const [details, setDetails] = useState<Record<string, boolean>>({})
  const [optionsOpen, setOptionsOpen] = useState<Record<string, boolean>>({})
  const [newKind, setNewKind] = useState<BuilderType>('text')
  const [focus, setFocus] = useState<{ path: string; input: 'key' | 'options'; select?: boolean } | null>(null)
  const root = useRef<HTMLDivElement>(null)
  const idPrefix = useId()
  const ids = useRef(new Map<string, string>())
  const nextId = useRef(0)
  const locked = readOnly || saving
  const errors = mode === 'builder' && draft.schema ? inlineErrors(draft.schema, draft.buffers) : []
  const rowId = (path: string) => {
    if (!ids.current.has(path)) ids.current.set(path, `${idPrefix}-field-${nextId.current++}`)
    return ids.current.get(path)!
  }

  useEffect(() => { onDirtyChange?.(dirty) }, [dirty, onDirtyChange])
  useEffect(() => {
    if (!dirty) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])
  useEffect(() => {
    if (!focus) return
    const frame = requestAnimationFrame(() => {
      const id = ids.current.get(focus.path)
      const input = id && document.getElementById(`${id}-${focus.input}`) as HTMLInputElement | HTMLTextAreaElement | null
      if (input) {
        input.focus({ preventScroll: true })
        input.scrollIntoView({ block: 'nearest', inline: 'nearest' })
        if (focus.select) input.select()
      }
    })
    return () => cancelAnimationFrame(frame)
  }, [focus])

  const change = (fn: (current: Draft) => Draft) => {
    if (readOnly || savingRef.current) return
    const next = fn(live.current)
    live.current = next; setDraft(next); setDirty(true); setError('')
  }
  const buffer = (path: string, patch: InlineBuffers[string]) => change((current) => ({
    ...current, buffers: { ...current.buffers, [path]: { ...current.buffers[path], ...patch } },
  }))
  const updateField = (parent: string, key: string, patch: Partial<ExtractSchema>, required?: boolean) => change((current) => {
    if (!current.schema) return current
    const path = fieldPath(parent, key)
    const object = schemaAt(current.schema, parent)
    const next = upsertField(current.schema, current.ui, parent, key, key,
      { ...schemaAt(current.schema, path), ...patch }, current.ui[path]?.label ?? '',
      required ?? !!object.required?.includes(key))
    // Editing a value must not reorder an imported field without UI order metadata.
    next.ui[path] = { ...current.ui[path] }
    return { ...current, ...next }
  })
  const toggleVerbatim = (parent: string, key: string, on: boolean) => {
    if (!live.current.schema || locked) return
    try {
      const next = setVerbatim({ schema: live.current.schema, ui: live.current.ui }, parent, key, on)
      change((current) => ({ ...current, schema: next.schema, ui: next.ui }))
    } catch (err) { setError(errorText(err)) }
  }
  const adoptVerbatim = (keys: string[]) => {
    if (!live.current.schema) return
    const next = adoptProposals({ schema: live.current.schema, ui: live.current.ui }, keys)
    if (next.adopted.length) change((current) => ({ ...current, schema: next.draft.schema, ui: next.draft.ui }))
  }
  const remapVisual = (remap: (path: string) => string) => {
    const mapping = (current: Record<string, boolean>) => Object.fromEntries(Object.entries(current).map(([p, value]) => [remap(p), value]))
    setExpanded(mapping); setDetails(mapping); setOptionsOpen(mapping)
    setPinned((p) => p === null ? null : remap(p))
    ids.current = new Map([...ids.current].map(([p, id]) => [remap(p), id]))
  }
  const locate = (problem: InlineError) => {
    setQuery(''); setPinned(problem.path)
    setExpanded((current) => ({ ...current, ...Object.fromEntries([...ids.current.keys()].filter((p) => inside(problem.path, p)).map((p) => [p, true])) }))
    if (problem.input === 'options') setOptionsOpen((current) => ({ ...current, [problem.path]: true }))
    setFocus({ ...problem })
  }
  const save = async () => {
    if (readOnly || savingRef.current) return
    const current = live.current
    if (mode === 'builder' && current.schema) {
      const problems = inlineErrors(current.schema, current.buffers)
      if (problems.length) { locate(problems[0]); return }
    }
    savingRef.current = true; setSaving(true); setError('')
    try {
      const next = mode === 'json'
        ? { schema: parseSchemaJson(rawRef.current), ui: current.ui, paths: {} as Record<string, string> }
        : current.schema ? materializeDraft(current.schema, current.ui, current.buffers) : null
      if (!next) throw new Error('这个模板是旧格式，请新建模板')
      const ui = pruneUi(next.schema, next.ui)
      await onSave({ data_schema: next.schema, ui, target: current.target, extraction_strategy: current.extraction_strategy })
      remapVisual((p) => next.paths[p] ?? p)
      const saved: Draft = { schema: next.schema, ui, target: current.target, extraction_strategy: current.extraction_strategy, buffers: {} }
      live.current = saved; baseline.current = saved; setDraft(saved)
      rawRef.current = JSON.stringify(next.schema, null, 2); setRaw(rawRef.current); setDirty(false)
      toast('字段已保存')
    } catch (err) { setError(errorText(err)) }
    finally { savingRef.current = false; setSaving(false) }
  }
  // Read live refs so keyboard save includes the focused input's most recent onChange.
  const saveRef = useRef(save)
  saveRef.current = save
  useEffect(() => {
    const shortcut = (event: globalThis.KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's' && !event.isComposing && root.current?.contains(document.activeElement)) {
        event.preventDefault(); void saveRef.current()
      }
    }
    window.addEventListener('keydown', shortcut)
    return () => window.removeEventListener('keydown', shortcut)
  }, [])

  const switchMode = (nextMode: 'builder' | 'json') => {
    if (savingRef.current || nextMode === mode) return
    try {
      const current = live.current
      if (nextMode === 'json') {
        if (!current.schema) throw new Error('这个模板是旧格式，请新建模板')
        const problems = inlineErrors(current.schema, current.buffers)
        if (problems.length) { locate(problems[0]); return }
        const next = materializeDraft(current.schema, current.ui, current.buffers)
        remapVisual((p) => next.paths[p] ?? p)
        live.current = { ...current, ...next, buffers: {} }; setDraft(live.current)
        rawRef.current = JSON.stringify(next.schema, null, 2); setRaw(rawRef.current)
      } else {
        const schema = parseSchemaJson(rawRef.current)
        const problem = issue(schema)
        if (problem) throw new Error(problem)
        live.current = { ...current, schema, ui: pruneUi(schema, current.ui), buffers: {} }; setDraft(live.current)
      }
      setMode(nextMode); setError('')
    } catch (err) { setError(errorText(err)) }
  }
  const add = (parent: string, kind: BuilderType, after: string | null = null, source?: string) => {
    if (!live.current.schema || locked) return
    try {
      const next = insertField({ schema: live.current.schema, ui: live.current.ui }, parent, kind, after, live.current.buffers, source)
      change((current) => ({ ...current, schema: next.schema, ui: next.ui, buffers: next.buffers }))
      setQuery(''); setPinned(next.path)
      if (childObject(schemaAt(next.schema, next.path))) setExpanded((current) => ({ ...current, [next.path]: true }))
      if (kind === 'enum') setOptionsOpen((current) => ({ ...current, [next.path]: true }))
      setFocus({ path: next.path, input: 'key', select: true })
    } catch (err) { setError(errorText(err)) }
  }
  const setType = async (parent: string, key: string, kind: BuilderType) => {
    if (!live.current.schema || locked) return
    const path = fieldPath(parent, key)
    const original = schemaAt(live.current.schema, path)
    if (builderType(original) === kind) return
    if (childObject(original) && !(await confirm(kind === 'object' || kind === 'object-list'
      ? { title: '改字段类型', message: '结果的结构会跟着变，子字段保留。', confirmText: '改类型' }
      : { title: '改字段类型', message: '新类型不能带子字段，现有的子字段会删掉。', confirmText: '改类型并删除子字段', destructive: true }))) return
    if (!live.current.schema) return
    const next = changeFieldType({ schema: live.current.schema, ui: live.current.ui }, parent, key, kind, live.current.buffers)
    remapVisual(next.remap)
    change((current) => ({ ...current, schema: next.schema, ui: next.ui, buffers: next.buffers }))
    if (childObject(schemaAt(next.schema, path))) setExpanded((current) => ({ ...current, [path]: true }))
    setOptionsOpen((current) => ({ ...current, [path]: kind === 'enum' }))
  }
  const discard = async () => {
    if (locked || !(await confirm({ title: '放弃修改', message: '会回到上次保存的内容。', confirmText: '放弃修改', destructive: true }))) return
    const saved = clone(baseline.current)
    live.current = saved; setDraft(saved); setDirty(false); setError('')
    rawRef.current = JSON.stringify(saved.schema, null, 2); setRaw(rawRef.current)
    if (mode === 'builder' && issue(saved.schema)) setMode('json')
  }
  const matches = (key: string, node: ExtractSchema, path: string): boolean => {
    const text = `${key} ${draft.buffers[path]?.key ?? ''} ${draft.ui[path]?.label ?? ''}`.toLocaleLowerCase()
    if (!query.trim() || text.includes(query.trim().toLocaleLowerCase()) || pinned === path) return true
    const object = childObject(node)
    return !!object && Object.entries(object.properties ?? {}).some(([name, child]) => matches(name, child, fieldPath(objectPath(path, node), name)))
  }

  const renderRows = (object: ExtractSchema, parent: string, depth = 0, ancestorMatches = false): ReactNode => {
    const entries = orderedProperties(object, draft.ui, parent)
    return entries.map(([key, node], index) => {
      const path = fieldPath(parent, key)
      const id = rowId(path)
      if (!ancestorMatches && !matches(key, node, path)) return null
      const label = draft.ui[path]?.label || draft.buffers[path]?.key || key
      const kind = builderType(node)
      const children = childObject(node)
      const open = !!children && (!!expanded[path] || !!query.trim())
      const keyError = errors.find((item) => item.path === path && item.input === 'key')
      const optionsError = errors.find((item) => item.path === path && item.input === 'options')
      return (
        <Fragment key={id}>
          <tr data-field-path={path} onFocusCapture={() => setPinned(path)} className="border-t border-border-default align-top">
            <td className="px-2 py-2" style={{ paddingLeft: 8 + depth * 24 }}><div className="flex items-center gap-1">
                {children && <Button variant="ghost" size="icon-sm" className="-ml-1 w-6" aria-label={`展开 ${label}`} aria-expanded={open} onClick={() => setExpanded((current) => ({ ...current, [path]: !open }))}>{open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}</Button>}
              <Input bare aria-label="字段名称" className="font-medium" value={draft.ui[path]?.label ?? ''} placeholder={key} disabled={locked} onChange={(event) => {
              const label = event.target.value
              change((current) => ({ ...current, ui: { ...current.ui, [path]: { ...current.ui[path], label } } }))
            }} onKeyDown={finishSingleLine} />
            </div></td>
            <td className="px-2 py-2">
                <Input bare id={`${id}-key`} aria-label="接口字段名" aria-invalid={!!keyError} aria-describedby={keyError ? `${id}-key-error` : undefined} className="font-mono text-xs" value={draft.buffers[path]?.key ?? key} disabled={locked} onChange={(event) => buffer(path, { key: event.target.value })} onKeyDown={finishSingleLine} />
              {keyError && <p id={`${id}-key-error`} className="mt-1 text-xs text-error-600">{keyError.message}</p>}
            </td>
            <td className="px-2 py-2">
              <Button variant="ghost" aria-label={`抽取说明 ${label}`} aria-expanded={!!details[path]} className="h-auto min-h-9 w-full justify-start whitespace-normal px-2 py-1.5 text-left font-normal" onClick={() => setDetails((current) => ({ ...current, [path]: !current[path] }))}>
                <span className={node.description ? 'line-clamp-2' : 'text-text-muted'}>{node.description || '添加说明'}</span>
              </Button>
            </td>
            <td className="px-2 py-2">
              {/* eslint-disable-next-line no-restricted-syntax -- 行内编辑，等逐字原文开关（#91）合入后一起换成 Select */}
              <select aria-label="字段类型" className={`${cellControl} min-w-[115px]`} value={kind} disabled={locked} onChange={(event) => void setType(parent, key, event.target.value as BuilderType)}>
                {Object.entries(BUILDER_TYPES).filter(([type]) => !depth || (type !== 'object' && type !== 'object-list')).map(([type, name]) => <option key={type} value={type}>{name}</option>)}
              </select>
              {depth === 0 && kind === 'text' && <Checkbox label="逐字原文" className="px-2 text-xs text-text-muted" aria-label={`逐字原文 ${label}`} title="模型只报内容在原文中的起止位置，程序从原文逐字切出。适合入排标准这类长段原文；不适合要归一、计算或很短的字段"
                  checked={node['x-neoflow-verbatim'] === true} disabled={locked}
                  onChange={(event) => toggleVerbatim(parent, key, event.target.checked)} />}
              {children && <span className="px-2 text-xs text-text-muted">{Object.keys(children.properties ?? {}).length} 个子字段</span>}
              {kind === 'enum' && <Button variant="link" aria-label={`候选值 ${label}`} aria-expanded={!!optionsOpen[path]} className={`px-2 text-xs ${optionsError ? 'text-error-600' : ''}`} onClick={() => setOptionsOpen((current) => ({ ...current, [path]: !current[path] }))}>{optionsError ? '选项有误' : `${draft.buffers[path]?.options === undefined ? node.enum?.length ?? 0 : enumOptions(draft.buffers[path].options!).length} 个选项`}</Button>}
            </td>
            <td className="px-3 py-4"><Checkbox aria-label="必填" title="原文里没有时，任务可能失败；不会让模型编造" checked={!!object.required?.includes(key)} disabled={locked} onChange={(event) => updateField(parent, key, {}, event.target.checked)} /></td>
            <td className="px-2 py-2.5 text-right">
              <Menu
                label={`更多 ${label}`}
                trigger={<MoreHorizontal className="h-4 w-4" />}
                triggerProps={{ disabled: locked }}
                items={[
                  ...(children ? [{ label: '添加子字段', onSelect: () => { setExpanded((current) => ({ ...current, [path]: true })); add(objectPath(path, node), 'text') } }] : []),
                  { label: '在下方插入', onSelect: () => add(parent, 'text', key) },
                  { label: '复制', onSelect: () => add(parent, kind ?? 'text', key, key) },
                  ...([-1, 1] as const).map((direction) => ({
                    label: direction < 0 ? '上移' : '下移',
                    disabled: direction < 0 ? index === 0 : index === entries.length - 1,
                    onSelect: () => change((current) => ({ ...current, ui: moveField(current.schema!, current.ui, parent, key, direction) })),
                  })),
                  null,
                  { label: '删除', destructive: true, onSelect: () => void confirm({ title: '删除字段', message: `删除「${label}」${children ? '和它的子字段' : ''}，保存后生效。`, confirmText: '删除', destructive: true }).then((ok) => {
                    if (!ok) return
                    change((current) => ({ ...current, ...removeField(current.schema!, current.ui, parent, key), buffers: Object.fromEntries(Object.entries(current.buffers).filter(([p]) => !inside(p, path))) }))
                  }) },
                ]}
              />
            </td>
          </tr>
          {details[path] && <tr><td colSpan={6} className="bg-bg-secondary px-4 py-4">
            <Field label={`${label}的抽取说明`} hint="写明从哪里取、怎么写，也可以放一个例子"><Textarea aria-label={`编辑抽取说明 ${label}`} value={node.description ?? ''} disabled={locked} onChange={(event) => updateField(parent, key, { description: event.target.value })} /></Field>
          </td></tr>}
          {kind === 'enum' && optionsOpen[path] && <tr><td colSpan={6} className="bg-bg-secondary px-4 py-4">
            <Field label={`${label}的选项`} hint="每行一个，可以整段粘贴" error={optionsError?.message}><Textarea id={`${id}-options`} aria-label={`编辑候选值 ${label}`} value={draft.buffers[path]?.options ?? node.enum?.map(String).join('\n') ?? ''} disabled={locked} onChange={(event) => buffer(path, { options: event.target.value })} /></Field>
          </td></tr>}
          {open && <>
            {renderRows(children!, objectPath(path, node), depth + 1, ancestorMatches || `${key} ${draft.ui[path]?.label ?? ''}`.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))}
            <tr><td colSpan={6} className="border-t border-border-default py-2 pl-10"><Button variant="link" disabled={locked} onClick={() => add(objectPath(path, node), 'text')}>添加子字段</Button></td></tr>
          </>}
        </Fragment>
      )
    })
  }

  return (
    <div ref={root} className="relative space-y-5" data-testid="extract-schema-editor">
      <div className="grid max-w-3xl gap-5 sm:grid-cols-2">
        <Field label="结果形式"><Select options={TARGETS} value={draft.target} disabled={locked} onChange={(target) => change((current) => ({ ...current, target, extraction_strategy: target === 'per_page' ? 'full_document' : current.extraction_strategy }))} /></Field>
        <Field label="抽取模式" hint={STRATEGY_HINTS[draft.extraction_strategy]}>
          <Select options={STRATEGIES.map((item) => ({ ...item, disabled: item.value !== 'full_document' && draft.target !== 'per_doc' }))} value={draft.extraction_strategy} disabled={locked} onChange={(extraction_strategy) => change((current) => ({ ...current, extraction_strategy }))} />
        </Field>
        {mode === 'builder' && <Field label="整体说明" hint="告诉模型这类文档是什么、有哪些通用规则。原文里找不到的字段会留空" className="sm:col-span-2">
          <Textarea aria-label="整体抽取说明" value={draft.schema?.description ?? ''} disabled={locked} onChange={(event) => { const description = event.target.value; change((current) => ({ ...current, schema: { ...current.schema, description } })) }} />
        </Field>}
      </div>
      <div className="flex flex-wrap items-center gap-2 pt-2">
        <h2 className="mr-2 text-base font-semibold">{Object.keys(draft.schema?.properties ?? {}).length} 个字段</h2>
        {mode === 'builder' && <SearchInput aria-label="搜索字段" className="w-full sm:w-56" placeholder="搜索字段" value={query} onChange={(event) => { setQuery(event.target.value); setPinned(null) }} />}
        <Segmented label="编辑方式" className="sm:ml-auto" options={EDIT_MODES} value={mode} onChange={switchMode} />
        {mode === 'builder' && !readOnly && <>
          <Select aria-label="新增字段类型" className="w-32" options={KIND_OPTIONS} value={newKind} disabled={locked} onChange={setNewKind} />
          <Button variant="secondary" disabled={locked} onClick={() => add('', newKind)}>新增字段</Button>
        </>}
      </div>
      {mode === 'builder' && draft.schema ? <>
        <VerbatimProposalsPanel configurationId={configurationId} schema={draft.schema} ui={draft.ui} target={draft.target} extractionStrategy={draft.extraction_strategy} readOnly={readOnly} onAdopt={adoptVerbatim} />
        <div className="overflow-x-auto rounded-lg border border-border-default">
          <Table plain className="min-w-[850px] table-fixed"><thead className="border-b border-border-default text-xs text-text-muted"><tr>
            <th className="w-[22%] px-4 py-2 font-normal">名称</th><th className="w-[20%] px-4 py-2 font-normal">接口字段名</th><th className="w-[31%] px-4 py-2 font-normal">抽取说明</th><th className="w-[15%] px-4 py-2 font-normal">类型</th><th className="w-[6%] whitespace-nowrap px-3 py-2 font-normal">必填</th><th className="w-[6%]"><span className="sr-only">操作</span></th>
          </tr></thead><tbody>{renderRows(draft.schema, '')}</tbody></Table>
          {!Object.entries(draft.schema.properties ?? {}).some(([key, node]) => matches(key, node, fieldPath('', key))) && <p className="p-6 text-center text-sm text-text-muted">{query ? '没有匹配的字段' : '还没有字段，先新增一个'}</p>}
        </div>
        {!readOnly && <Button variant="link" disabled={locked} onClick={() => add('', newKind)}>继续新增</Button>}
      </> : <div className="space-y-2">
        {issue(draft.schema) && <Notice tone="warning">{issue(draft.schema)}</Notice>}
        <p className="text-sm text-text-secondary">直接改字段定义（JSON Schema），保存时会检查格式。</p>
        <Textarea aria-label="JSON Schema" className="min-h-[420px] font-mono text-xs" spellCheck={false} value={raw} disabled={locked} onChange={(event) => { rawRef.current = event.target.value; setRaw(event.target.value); setDirty(true); setError('') }} />
      </div>}
      {!readOnly && (dirty || saving || error) && <div data-testid="save-bar" className="sticky -bottom-6 z-20 -mx-4 flex flex-wrap items-center gap-3 border-t border-border-default bg-bg-primary px-4 py-3 md:-mx-8 md:px-8">
        <div className="min-w-0 flex-1 text-sm" aria-live="polite">
          <p>{error ? <span role="alert" className="break-words text-error-600">{error}</span> : errors.length > 0 ? <Button variant="link" className="text-error-600" onClick={() => locate(errors[0])}>有 {errors.length} 处要改，点这里定位</Button> : '有未保存的修改'}</p>
        </div>
        <Button variant="secondary" disabled={locked || !dirty} onClick={() => void discard()}>放弃修改</Button>
        <Button loading={saving} disabled={locked || !dirty || errors.length > 0} onClick={() => void save()}>保存字段</Button>
      </div>}
    </div>
  )
}
