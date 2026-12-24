import { useCallback, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { documentKeys } from '@/hooks/useDocuments'
import { getApiErrorMessage } from '@/lib/apiError'
import { EMPTY_SLOTS, placeInSlots, updateSlot, type Slot, type SlotIndex, type Slots } from '@/lib/compare'
import { uploadGroups } from '@/lib/filePolicy'
import { documentsService } from '@/services/documents'

let uploads = 0

const chosen = ({ documentId, name }: { documentId: string; name: string }): Slot => ({ key: `doc-${documentId}`, name, documentId, status: 'ready' })

/** 比对页的两个位置：上传、挑已有文档、交换、移除。 */
export function useCompareSlots() {
  const [slots, setSlots] = useState<Slots>(EMPTY_SLOTS)
  const [rejected, setRejected] = useState<string[]>([])
  const queryClient = useQueryClient()

  const addDocuments = useCallback((documents: { documentId: string; name: string }[], at: SlotIndex = 0) => {
    setRejected(documents.length > 2 ? [`一次只比两份，另外 ${documents.length - 2} 份没有放进来。`] : [])
    setSlots((current) => placeInSlots(current, documents.map(chosen), at))
  }, [])

  const upload = async (files: File[], at: SlotIndex, merge: boolean) => {
    const { groups, rejected: refused } = uploadGroups(files, merge)
    setRejected(groups.length > 2 ? [...refused, `一次只比两份，另外 ${groups.length - 2} 份没有上传。`] : refused)
    const queued = groups.slice(0, 2).map((group) => {
      const name = group.length > 1 ? `${group.map((file) => file.name).join(' + ')}（${group.length} 个文件合并）` : group[0].name
      uploads += 1
      return { group, slot: { key: `upload-${uploads}`, name, status: 'uploading' } as Slot }
    })
    setSlots((current) => placeInSlots(current, queued.map((item) => item.slot), at))
    for (const { group, slot } of queued) {
      try {
        const uploaded = await documentsService.upload(group)
        setSlots((current) => updateSlot(current, slot.key, { status: 'ready', documentId: uploaded.document_id }))
        void queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
      } catch (error) {
        setSlots((current) => updateSlot(current, slot.key, { status: 'failed', error: getApiErrorMessage(error, '文档上传失败，请稍后重试') }))
      }
    }
  }

  return {
    slots,
    rejected,
    upload,
    addDocuments,
    swap: () => setSlots(([before, after]) => [after, before]),
    clear: (at: SlotIndex) => setSlots(([before, after]) => (at === 0 ? [null, after] : [before, null])),
  }
}
