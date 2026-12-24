import { useState, type ReactNode } from 'react'
import { Plus } from 'lucide-react'
import { FileSwitcher } from '@/components/document/FileSwitcher'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { FileDrop } from '@/components/ui/file-drop'
import { Notice } from '@/components/ui/notice'
import { Spinner } from '@/components/ui/spinner'
import type { useWorkFiles, WorkVerb } from '@/hooks/useWorkFiles'
import { ACCEPT_EXTENSIONS, uploadHint } from '@/lib/filePolicy'
import type { WorkFileStatus } from '@/lib/workFiles'
import { AddFilesDrawer } from './AddFilesDrawer'

const SWITCHER_STATE: Partial<Record<WorkFileStatus, 'running' | 'failed'>> = {
  uploading: 'running', running: 'running', failed: 'failed', 'upload-failed': 'failed',
}

/** 左侧：这次处理的文件和选中那份的原件。children 是选中文件的原件查看器。 */
export function FilesPane({ work, verb, children }: {
  work: ReturnType<typeof useWorkFiles>
  verb: WorkVerb
  children: ReactNode
}) {
  const { files, selected, rejected } = work
  const [merge, setMerge] = useState(false)
  const [adding, setAdding] = useState(false)
  const labels: Record<WorkFileStatus, string> = {
    uploading: '上传中', 'upload-failed': '上传失败', ready: `待${verb}`, running: `${verb}中`, done: `已${verb}`, failed: `${verb}失败`,
  }
  const upload = (incoming: File[]) => void work.upload(incoming, merge)
  const problems = rejected.length > 0 && <Notice tone="error">{rejected.map((line, index) => <p key={index} className="break-all">{line}</p>)}</Notice>
  const library = <Button variant="link" onClick={() => setAdding(true)}>从已有文档里选</Button>

  return (
    <>
      {!files.length ? (
        <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 overflow-auto p-6">
          <FileDrop className="max-h-96 min-h-48 max-w-xl flex-1" accept={ACCEPT_EXTENSIONS} hint={uploadHint(merge)} onFiles={upload} />
          <Checkbox label="多个文件合成一份文档" checked={merge} onChange={(event) => setMerge(event.target.checked)} />
          {library}
          {problems}
        </div>
      ) : (
        <>
          <div className="flex items-center gap-2 px-3 py-2">
            <div className="min-w-0 flex-1">
              <FileSwitcher
                label={`要${verb}的文件`}
                selected={selected?.key ?? null}
                onSelect={work.select}
                onRemove={(key) => void work.remove(key)}
                files={files.map((file) => ({ id: file.key, name: file.name, state: SWITCHER_STATE[file.status], note: file.error || labels[file.status] }))}
              />
            </div>
            <Button variant="secondary" size="sm" onClick={() => setAdding(true)}><Plus className="h-4 w-4" />添加文件</Button>
          </div>
          {problems && <div className="px-3 pb-2">{problems}</div>}
          <div className="min-h-0 flex-1">
            {selected?.status === 'uploading' ? (
              <p role="status" className="flex h-full items-center justify-center gap-2 bg-bg-tertiary text-sm text-text-muted"><Spinner />上传中</p>
            ) : selected?.status === 'upload-failed' ? (
              <div className="p-4"><Notice tone="error">{selected.name}：{selected.error}</Notice></div>
            ) : children}
          </div>
        </>
      )}
      {adding && (
        <AddFilesDrawer
          presentIds={new Set(files.flatMap((file) => file.documentId ?? []))}
          merge={merge}
          onMergeChange={setMerge}
          onFiles={upload}
          onAdd={work.addDocuments}
          onClose={() => setAdding(false)}
        />
      )}
    </>
  )
}
