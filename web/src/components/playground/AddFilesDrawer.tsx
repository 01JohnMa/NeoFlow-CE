import { useEffect, useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog } from '@/components/ui/dialog'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { FileDrop } from '@/components/ui/file-drop'
import { SearchInput } from '@/components/ui/input'
import { Notice } from '@/components/ui/notice'
import { documentKeys } from '@/hooks/useDocuments'
import { getApiErrorMessage } from '@/lib/apiError'
import { ACCEPT_EXTENSIONS, uploadHint } from '@/lib/filePolicy'
import { formatDate } from '@/lib/utils'
import { documentDisplayName } from '@/lib/workbench'
import { documentsService } from '@/services/documents'
import type { Document } from '@/types'

const nameOf = (doc: Document) => documentDisplayName(doc) || `文档 ${doc.id.slice(0, 8)}`

/** 添加文件：传新的，或从已有文档里挑。打开时才渲染，关掉就清空搜索和勾选。 */
export function AddFilesDrawer({ presentIds, merge, onMergeChange, onFiles, onAdd, onClose }: {
  presentIds: Set<string>
  merge: boolean
  onMergeChange: (merge: boolean) => void
  onFiles: (files: File[]) => void
  onAdd: (documents: { documentId: string; name: string }[]) => void
  onClose: () => void
}) {
  const [search, setSearch] = useState('')
  const [keyword, setKeyword] = useState('')
  // 连名字一起记：换了搜索词，之前勾的不在列表里了也还算数。
  const [picked, setPicked] = useState(new Map<string, string>())

  useEffect(() => {
    const timer = window.setTimeout(() => setKeyword(search.trim()), 300)
    return () => window.clearTimeout(timer)
  }, [search])

  const params = { page: 1, limit: 50, q: keyword || undefined }
  const query = useQuery({
    queryKey: documentKeys.list(params),
    queryFn: () => documentsService.list(params),
    staleTime: 15000,
    placeholderData: keepPreviousData,
  })
  const documents = query.data?.items ?? []
  const addable = documents.filter((doc) => !presentIds.has(doc.id))
  const allPicked = addable.length > 0 && addable.every((doc) => picked.has(doc.id))

  const toggle = (docs: Document[], on: boolean) => {
    const next = new Map(picked)
    for (const doc of docs) {
      if (on) next.set(doc.id, nameOf(doc))
      else next.delete(doc.id)
    }
    setPicked(next)
  }

  return (
    <Dialog
      title="添加文件"
      side="right"
      onClose={onClose}
      footer={(
        <Button disabled={!picked.size} onClick={() => { onAdd(Array.from(picked, ([documentId, name]) => ({ documentId, name }))); onClose() }}>
          添加{picked.size > 0 ? ` ${picked.size} 份文档` : ''}
        </Button>
      )}
    >
      <div className="space-y-3">
        <FileDrop compact accept={ACCEPT_EXTENSIONS} hint={uploadHint(merge)} onFiles={(files) => { onFiles(files); onClose() }} />
        <Checkbox label="多个文件合成一份文档" checked={merge} onChange={(event) => onMergeChange(event.target.checked)} />
        <SearchInput aria-label="搜索文档" placeholder="搜索已上传的文档" value={search} onChange={(event) => setSearch(event.target.value)} />
        {query.isLoading ? <RowsSkeleton /> : query.isError ? (
          <Notice tone="error" action={<Button variant="secondary" size="sm" onClick={() => void query.refetch()}>重试</Button>}>
            文档列表加载失败：{getApiErrorMessage(query.error, '请稍后重试')}
          </Notice>
        ) : documents.length === 0 ? (
          keyword ? <p className="py-4 text-sm text-text-secondary">没有匹配的文档。</p> : <EmptyState title="还没有文档" body="在上面选文件上传。" />
        ) : (
          <>
            {addable.length > 0 && <Checkbox label="全选" checked={allPicked} onChange={() => toggle(addable, !allPicked)} />}
            <ul className="divide-y divide-border-default border-t border-border-default">
              {documents.map((doc) => {
                const present = presentIds.has(doc.id)
                return (
                  <li key={doc.id} className="flex items-center gap-3">
                    <Checkbox
                      className="min-w-0 flex-1 py-2"
                      checked={present || picked.has(doc.id)}
                      disabled={present}
                      onChange={(event) => toggle([doc], event.target.checked)}
                      label={<span className="min-w-0 truncate" title={nameOf(doc)}>{nameOf(doc)}</span>}
                    />
                    <span className="shrink-0 text-xs tabular-nums text-text-muted">{present ? '已添加' : formatDate(doc.created_at)}</span>
                  </li>
                )
              })}
            </ul>
          </>
        )}
      </div>
    </Dialog>
  )
}
