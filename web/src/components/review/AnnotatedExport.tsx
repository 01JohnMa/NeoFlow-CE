import { useState } from 'react'
import { useQueries } from '@tanstack/react-query'
import { FileDown } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Menu } from '@/components/ui/menu'
import { toast } from '@/components/ui/toastStore'
import { Tooltip } from '@/components/ui/tooltip'
import { describeApiError } from '@/lib/apiError'
import { canAnnotate } from '@/lib/review'
import { documentsService } from '@/services/documents'
import { reviewService } from '@/services/review'

const UNSUPPORTED = '只有 PDF 和 Word（.docx）能导出批注版'

/** 导出带批注的原件。一次审了几份时从菜单里挑一份。 */
export function AnnotatedExport({ jobId, documents }: { jobId: string; documents: { documentId: string; name: string }[] }) {
  const [busy, setBusy] = useState(false)
  const found = useQueries({
    queries: documents.map(({ documentId }) => ({
      queryKey: ['document-status', documentId],
      queryFn: () => documentsService.getStatus(documentId),
      staleTime: 60000,
    })),
  })
  // 还没查到时不拦，由服务端判断。
  const items = documents.map((document, index) => {
    const original = found[index]?.data
    return { ...document, supported: !original?.original_file_name || canAnnotate(original.original_file_name) }
  })

  const download = async ({ documentId, name }: { documentId: string; name: string }) => {
    setBusy(true)
    try {
      await reviewService.downloadAnnotated(jobId, documentId, `${name.replace(/\.[^.]+$/, '')}-审核批注${/\.[^.]+$/.exec(name)?.[0] ?? ''}`)
    } catch (error) {
      toast(describeApiError(error, '导出批注版失败，请稍后重试'))
    } finally {
      setBusy(false)
    }
  }

  const content = <><FileDown className="h-4 w-4" />导出批注版</>

  if (!items.some((item) => item.supported)) {
    // 不用 disabled：那样键盘停不上去，提示也弹不出来。
    return (
      <Tooltip label={UNSUPPORTED}>
        <Button variant="ghost" size="sm" aria-disabled="true" className="cursor-not-allowed text-text-muted hover:bg-transparent hover:text-text-muted" onClick={() => toast(UNSUPPORTED)}>{content}</Button>
      </Tooltip>
    )
  }
  if (items.length === 1) {
    return <Button variant="ghost" size="sm" loading={busy} onClick={() => void download(items[0])}>{content}</Button>
  }
  return (
    <Menu
      label="导出批注版"
      triggerProps={{ variant: 'ghost', size: 'sm', loading: busy }}
      trigger={content}
      items={items.map((item) => ({
        label: item.supported ? item.name : `${item.name}（只支持 PDF 和 Word）`,
        disabled: !item.supported,
        onSelect: () => void download(item),
      }))}
    />
  )
}
