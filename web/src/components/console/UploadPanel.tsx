import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { documentKeys } from '@/hooks/useDocuments'
import { documentsService } from '@/services/documents'
import { Button } from '@/components/ui/button'
import { FileDrop } from '@/components/ui/file-drop'
import { Notice } from '@/components/ui/notice'
import { Segmented } from '@/components/ui/tabs'
import { describeApiError } from '@/lib/apiError'
import { ACCEPT_EXTENSIONS, MAX_FILE_BYTES, fileProblem, formatMegabytes, mergeProblem } from '@/lib/filePolicy'
import { runUpload, type UploadItem } from '@/lib/uploadQueue'
import { cn, formatFileSize } from '@/lib/utils'

const STATUS_TEXT = { waiting: '等待', uploading: '上传中', done: '已上传', failed: '失败' }

/** 文档页的上传抽屉：选好文件后一起上传，全部成功交给 onUploaded。 */
export function UploadPanel({ onUploaded }: { onUploaded: () => void }) {
  const queryClient = useQueryClient()
  const nextId = useRef(0)
  const mounted = useRef(true)
  const [items, setItems] = useState<UploadItem[]>([])
  const [rejected, setRejected] = useState<string[]>([])
  const [merge, setMerge] = useState(false)
  const [running, setRunning] = useState(false)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const pending = items.filter((item) => item.status !== 'done')
  const merging = merge && pending.length > 1
  const problem = merging ? mergeProblem(pending.map((item) => item.file)) : null
  const retrying = pending.some((item) => item.status === 'failed')

  const add = (files: File[]) => {
    if (running || !files.length) return
    const bad: string[] = []
    const added: UploadItem[] = []
    for (const file of files) {
      const reason = fileProblem(file)
      if (reason) bad.push(`${file.name}：${reason}`)
      else added.push({ id: nextId.current++, file, status: 'waiting' })
    }
    setRejected(bad)
    setItems((current) => [...current, ...added])
  }

  const start = async () => {
    setRunning(true)
    setRejected([])
    const succeeded = await runUpload(items, merging, {
      upload: (files) => documentsService.upload(files),
      update: (ids, patch) => setItems((current) => current.map((item) => (ids.includes(item.id) ? { ...item, ...patch } : item))),
      describe: (error) => describeApiError(error, '上传失败'),
    })
    void queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
    // 抽屉已经关掉就不再回调。
    if (!mounted.current) return
    setRunning(false)
    if (succeeded) onUploaded()
  }

  return (
    <section aria-label="上传文档" className="space-y-4">
      <FileDrop
        accept={ACCEPT_EXTENSIONS}
        compact={items.length > 0}
        disabled={running}
        label={items.length ? '继续添加文件' : '选择文件，或拖到这里'}
        hint={items.length ? undefined : `PDF、Word、图片和表格，可以一次选多个，每个不超过 ${formatMegabytes(MAX_FILE_BYTES)}`}
        onFiles={add}
      />

      {rejected.length > 0 && <Notice tone="error">{rejected.map((line) => <p key={line} className="break-all">{line}</p>)}</Notice>}

      {items.length > 0 && (
        <ul aria-label="已选文件" className="max-h-64 divide-y divide-border-default overflow-auto rounded-lg bg-bg-card px-4">
          {items.map((item) => (
            <li key={item.id} className="flex items-start gap-3 py-2 text-sm">
              <div className="min-w-0 flex-1">
                <p className="truncate" title={item.file.name}>{item.file.name}</p>
                {item.error && <p className="break-words text-xs text-error-600">{item.error}</p>}
              </div>
              <span className="shrink-0 tabular-nums text-text-muted">{formatFileSize(item.file.size)}</span>
              <span role="status" className={cn('w-12 shrink-0 text-right', item.status === 'failed' ? 'text-error-600' : 'text-text-secondary')}>
                {STATUS_TEXT[item.status]}
              </span>
              <Button variant="ghost" size="icon-sm" className="-my-1 shrink-0" aria-label={`移除 ${item.file.name}`} disabled={running} onClick={() => setItems((current) => current.filter((other) => other.id !== item.id))}>
                <X className="h-4 w-4" />
              </Button>
            </li>
          ))}
        </ul>
      )}

      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        {pending.length > 1 && (
          <Segmented
            label="多个文件的处理方式"
            value={merge ? 'merge' : 'each'}
            onChange={(value) => { if (!running) setMerge(value === 'merge') }}
            options={[{ value: 'each', label: '每个文件一份文档' }, { value: 'merge', label: '合成一份文档' }]}
          />
        )}
        <Button className="ml-auto" loading={running} disabled={!pending.length || !!problem} onClick={() => void start()}>
          {retrying ? '重试失败的文件' : '上传'}
        </Button>
      </div>
      {problem && <Notice tone="error">{problem}</Notice>}
    </section>
  )
}
