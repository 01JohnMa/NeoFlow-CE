import { useEffect, useState } from 'react'
import { ChevronDown, ChevronUp, MoreHorizontal, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Field } from '@/components/ui/field'
import { FileDrop } from '@/components/ui/file-drop'
import { Input } from '@/components/ui/input'
import { Menu } from '@/components/ui/menu'
import { Notice } from '@/components/ui/notice'
import { SectionTitle } from '@/components/ui/panel'
import { Select } from '@/components/ui/select'
import { Steps } from '@/components/ui/steps'
import { Segmented } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import * as sdkApi from '@/services/sdk'
import type {
  SDKCommitResult,
  SDKConfirmTemplatePayload,
  SDKDetectedField,
  SDKDocumentAnalysis,
  SDKSession,
} from '@/types'
import { getApiErrorMessage } from '@/lib/apiError'
import { generateTemplateCode } from '@/lib/configuration'

interface AiTemplateWizardProps {
  initialSessionId?: string | null
  onSessionChange?: (sessionId: string | null) => void
  onCommitted: (configurationId: string) => void | Promise<void>
}

const STEPS = ['上传样例', '建议字段', '确认字段']
const MODES = [{ value: 'pipeline', label: '快速' }, { value: 'vlm', label: '高精度' }] as const
const FIELD_TYPES = [{ value: 'text', label: '文本' }, { value: 'date', label: '日期' }, { value: 'number', label: '数值' }] as const

const createEmptyField = (index: number): SDKDetectedField => ({
  field_key: `field_${index + 1}`,
  field_label: '新字段',
  field_type: 'text',
  extraction_hint: '',
  sample_value: null,
})

export function AiTemplateWizard({
  initialSessionId,
  onSessionChange,
  onCommitted,
}: AiTemplateWizardProps) {
  const [file, setFile] = useState<File | null>(null)
  const [session, setSession] = useState<SDKSession | null>(null)
  const [analysis, setAnalysis] = useState<SDKDocumentAnalysis | null>(null)
  const [fields, setFields] = useState<SDKDetectedField[]>([])
  const [templateName, setTemplateName] = useState('')
  const [templateCode, setTemplateCode] = useState('')
  const [parseMode, setParseMode] = useState<'pipeline' | 'vlm'>('pipeline')
  const [instruction, setInstruction] = useState('')
  const [description, setDescription] = useState('')
  const [prompt, setPrompt] = useState('')
  const [configRevision, setConfigRevision] = useState(0)
  const [promptRevision, setPromptRevision] = useState<number | null>(null)
  const [commitResult, setCommitResult] = useState<SDKCommitResult | null>(null)
  const [loadingAction, setLoadingAction] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const handleAbandon = () => {
    if (!session || commitResult) return
    void runAction('abandon', async () => {
      await sdkApi.deleteSDKSession(session.id)
      setSession(null)
      onSessionChange?.(null)
      resetAnalysisState()
      setFile(null)
    })
  }
  const fieldKeys = fields.map((field) => field.field_key.trim()).filter(Boolean)
  const hasFieldErrors = fields.some(
    (field) => !field.field_key.trim() || !field.field_label.trim(),
  )
  const hasDuplicateFieldKeys = fieldKeys.length !== new Set(fieldKeys).size
  const promptIsCurrent = promptRevision === configRevision
  const canCommit = Boolean(
    session
      && fields.length > 0
      && !hasFieldErrors
      && !hasDuplicateFieldKeys,
  )

  const validationMessage = (() => {
    if (!analysis) return null
    if (fields.length === 0) return '至少要有一个字段'
    if (hasFieldErrors) return '字段名称和接口字段名都要填'
    if (hasDuplicateFieldKeys) return '接口字段名不能重复'
    return null
  })()

  const markConfigChanged = () => {
    setConfigRevision((revision) => revision + 1)
  }

  const resetGeneratedArtifacts = () => {
    setPrompt('')
    setPromptRevision(null)
  }

  const resetAnalysisState = () => {
    setAnalysis(null)
    setFields([])
    setDescription('')
    setConfigRevision(0)
    resetGeneratedArtifacts()
    setCommitResult(null)
  }

  const runAction = async (name: string, action: () => Promise<void>) => {
    setLoadingAction(name)
    setError(null)
    try {
      await action()
    } catch (err) {
      setError(getApiErrorMessage(err, err instanceof Error ? err.message : '操作失败'))
    } finally {
      setLoadingAction(null)
    }
  }

  const handleCreateSession = () => {
    if (!file || !templateName.trim()) return
    const code = templateCode.trim() || generateTemplateCode()
    void runAction('upload', async () => {
      const created = await sdkApi.createSDKSession(file, {
        templateName: templateName.trim(),
        templateCode: code,
        parseMode,
        instruction,
      })
      setSession(created)
      onSessionChange?.(created.id)
      resetAnalysisState()
    })
  }

  const handleRetryParse = () => {
    if (!session) return
    void runAction('retry-parse', async () => {
      const updated = await sdkApi.retrySDKParse(session.id)
      setSession(updated)
      onSessionChange?.(updated.id)
    })
  }

  const sessionId = session?.id
  const sessionState = session?.state

  useEffect(() => {
    if (!initialSessionId || session) return
    let cancelled = false
    sdkApi
      .getSDKSession(initialSessionId)
      .then((restored) => {
        if (cancelled) return
        setSession(restored)
        setTemplateName((value) => value || restored.template_name)
        setTemplateCode((value) => value || restored.template_code)
        setParseMode(restored.parse_mode)
        setInstruction((value) => value || restored.instruction || '')
      })
      .catch(() => {
        if (!cancelled) setError('会话已失效，请重新上传样例')
      })
    return () => {
      cancelled = true
    }
  }, [initialSessionId, session])

  useEffect(() => {
    if (!sessionId || sessionState !== 'parsing') return
    const timer = window.setInterval(() => {
      sdkApi
        .getSDKSession(sessionId)
        .then((updated) => setSession(updated))
        .catch(() => undefined)
    }, 2000)
    return () => window.clearInterval(timer)
  }, [sessionId, sessionState])

  const handleAnalyze = () => {
    if (!session) return
    void runAction('analyze', async () => {
      const result = await sdkApi.analyzeSDKSession(session.id)
      setAnalysis(result)
      setFields(result.detected_fields)
      setDescription(`由 AI 根据 ${session.file_name} 建议字段`)
      setConfigRevision((revision) => revision + 1)
      resetGeneratedArtifacts()
      setCommitResult(null)
    })
  }

  const buildConfirmPayload = (): SDKConfirmTemplatePayload => ({
    template_name: (templateName || session?.template_name || '').trim(),
    template_code: (templateCode || session?.template_code || '').trim(),
    description: description.trim() || null,
    fields: fields.map((field) => ({
      ...field,
      field_key: field.field_key.trim(),
      field_label: field.field_label.trim(),
      extraction_hint: field.extraction_hint.trim(),
    })),
  })

  const confirmCurrentTemplate = async () => {
    if (!session) return
    await sdkApi.confirmSDKTemplate(session.id, buildConfirmPayload())
  }

  const handleGeneratePrompt = () => {
    if (!session || !canCommit) return
    void runAction('prompt', async () => {
      await confirmCurrentTemplate()
      const generated = await sdkApi.generateSDKPrompt(session.id)
      setPrompt(generated)
      setPromptRevision(configRevision)
    })
  }

  const handleCommit = () => {
    if (!session || !canCommit || commitResult || loadingAction) return
    void runAction('commit', async () => {
      await confirmCurrentTemplate()
      let finalPrompt = prompt
      if (!finalPrompt.trim() || !promptIsCurrent) {
        finalPrompt = await sdkApi.generateSDKPrompt(session.id)
        setPrompt(finalPrompt)
        setPromptRevision(configRevision)
      }
      const result = await sdkApi.commitSDKSession(session.id, { prompt: finalPrompt })
      setCommitResult(result)
      await onCommitted(result.configuration_id)
    })
  }

  const updateTemplateField = (patch: {
    description?: string
  }) => {
    if (patch.description !== undefined) setDescription(patch.description)
    markConfigChanged()
  }

  const updateField = (index: number, patch: Partial<SDKDetectedField>) => {
    setFields((prev) => prev.map((field, i) => (i === index ? { ...field, ...patch } : field)))
    markConfigChanged()
  }

  const moveField = (index: number, direction: 'up' | 'down') => {
    setFields((prev) => {
      const swapIndex = direction === 'up' ? index - 1 : index + 1
      if (swapIndex < 0 || swapIndex >= prev.length) return prev
      const next = [...prev]
      ;[next[index], next[swapIndex]] = [next[swapIndex], next[index]]
      return next
    })
    markConfigChanged()
  }

  const addField = () => {
    setFields((prev) => [...prev, createEmptyField(prev.length)])
    markConfigChanged()
  }

  const removeField = (index: number) => {
    setFields((prev) => prev.filter((_, i) => i !== index))
    markConfigChanged()
  }

  return (
    <div className="space-y-8">
      <div className="flex flex-wrap items-center gap-3">
        <Steps label="草拟进度" steps={STEPS} current={analysis ? 2 : session ? 1 : 0} />
        {session && !commitResult && <Button variant="ghost" className="ml-auto" loading={loadingAction === 'abandon'} onClick={handleAbandon}>放弃这次草拟</Button>}
      </div>

      {error && <Notice tone="error">{error}</Notice>}

      {!session && (
        <form className="space-y-5" onSubmit={(event) => { event.preventDefault(); handleCreateSession() }}>
          <Field label="模板名称" required><Input value={templateName} placeholder="例如：检测报告" onChange={(e) => setTemplateName(e.target.value)} /></Field>
          <div className="space-y-2">
            <p className="text-sm font-medium">样例文档</p>
            <FileDrop
              multiple={false}
              compact={!!file}
              accept=".pdf,.png,.jpg,.jpeg,.tiff,.bmp"
              label={file ? '换一份文件' : '选一份有代表性的文档，或拖到这里'}
              hint={file ? undefined : 'PDF 或图片'}
              onFiles={([next]) => { setFile(next); resetAnalysisState() }}
            />
            {file && <p className="truncate text-sm">已选 {file.name}</p>}
          </div>
          <Field label="想抽哪些内容" hint="可以不填，AI 会根据样例自己判断"><Input value={instruction} placeholder="例如：重点抽金额与日期" onChange={(e) => setInstruction(e.target.value)} /></Field>
          <div className="space-y-1.5">
            <p className="text-sm font-medium">解析方式</p>
            <Segmented label="解析方式" options={MODES} value={parseMode} onChange={setParseMode} />
            <p className="text-xs text-text-muted">{parseMode === 'vlm' ? '适合扫描件和复杂版式，慢一些。' : '适合能选中文字的 PDF。'}</p>
          </div>
          <Button type="submit" disabled={!file || !templateName.trim()} loading={loadingAction === 'upload'}>上传并解析</Button>
        </form>
      )}

      {session && !analysis && (
        <section className="space-y-4">
          <SectionTitle>{session.file_name}</SectionTitle>
          {session.state === 'parsing' && (
            <div>
              <div role="progressbar" aria-label="解析进度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={session.parse_progress ?? 5} className="h-1.5 w-full overflow-hidden rounded-full bg-bg-tertiary">
                <div className="h-full rounded-full bg-primary-600" style={{ width: `${session.parse_progress ?? 5}%` }} />
              </div>
              <p className="mt-2 text-sm text-text-secondary">正在解析样例，进度会自动更新。</p>
            </div>
          )}
          {session.state === 'parse_failed' && (
            <Notice tone="error" action={<Button size="sm" variant="secondary" onClick={handleRetryParse} loading={loadingAction === 'retry-parse'}>重新解析</Button>}>{session.parse_error || '解析失败'}</Notice>
          )}
          {session.state === 'parsed' && <p className="text-sm text-text-secondary">样例已解析完。接下来由 AI 读一遍，建议要抽取的字段。</p>}
          {session.state !== 'parse_failed' && <Button onClick={handleAnalyze} disabled={session.state !== 'parsed'} loading={loadingAction === 'analyze'}>让 AI 建议字段</Button>}
        </section>
      )}

      {analysis && (
        <>
          <Field label="模板说明" hint="给同事看的，不影响抽取"><Input value={description} onChange={(e) => updateTemplateField({ description: e.target.value })} /></Field>

          <section className="space-y-1">
            <SectionTitle action={<Button variant="secondary" onClick={addField}><Plus className="h-4 w-4" />新增字段</Button>}>{fields.length} 个字段</SectionTitle>
            <ul className="divide-y divide-border-default border-y border-border-default">
              {fields.map((field, index) => (
                <li key={`${field.field_key}-${index}`} className="grid gap-3 py-4 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_112px_32px]">
                  <Input aria-label="字段名称" value={field.field_label} onChange={(e) => updateField(index, { field_label: e.target.value })} />
                  <Input aria-label="接口字段名" className="font-mono" value={field.field_key} onChange={(e) => updateField(index, { field_key: e.target.value })} />
                  <Select aria-label="类型" options={FIELD_TYPES} value={field.field_type} onChange={(value) => updateField(index, { field_type: value })} />
                  <Menu
                    label={`${field.field_label} 的操作`}
                    trigger={<MoreHorizontal className="h-4 w-4" />}
                    items={[
                      { label: '上移', icon: <ChevronUp className="h-4 w-4" />, disabled: index === 0, onSelect: () => moveField(index, 'up') },
                      { label: '下移', icon: <ChevronDown className="h-4 w-4" />, disabled: index === fields.length - 1, onSelect: () => moveField(index, 'down') },
                      null,
                      { label: '删除', icon: <Trash2 className="h-4 w-4" />, destructive: true, onSelect: () => removeField(index) },
                    ]}
                  />
                  <Textarea aria-label={`${field.field_label} 的抽取说明`} placeholder="抽取说明：从哪里取、怎么写" rows={2} className="min-h-0 sm:col-span-3" value={field.extraction_hint} onChange={(e) => updateField(index, { extraction_hint: e.target.value })} />
                  {field.sample_value && <p className="text-xs text-text-muted sm:col-span-3">样例里的值：{field.sample_value}</p>}
                </li>
              ))}
            </ul>
          </section>

          {prompt && (
            <Field label="整体说明" hint={promptIsCurrent ? '抽取时会和字段一起交给模型' : '字段改过了，保存时会重新生成'}>
              <Textarea className="min-h-56" value={prompt} onChange={(e) => { setPrompt(e.target.value); setPromptRevision(configRevision) }} />
            </Field>
          )}
          {validationMessage && <Notice tone="warning">{validationMessage}</Notice>}
          {commitResult && <Notice>已保存为草稿，共 {commitResult.field_count} 个字段。确认后再发布。</Notice>}
          <div className="flex flex-wrap gap-2">
            <Button onClick={handleCommit} disabled={!canCommit || !!commitResult || loadingAction !== null} loading={loadingAction === 'commit'}>保存为模板草稿</Button>
            <Button variant="secondary" onClick={handleGeneratePrompt} disabled={!canCommit || loadingAction !== null} loading={loadingAction === 'prompt'}>{prompt ? '重新生成整体说明' : '先看整体说明'}</Button>
          </div>
        </>
      )}
    </div>
  )
}
