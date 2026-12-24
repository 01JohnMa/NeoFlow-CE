import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Dialog } from '@/components/ui/dialog'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { useRenameDocument } from '@/hooks/useDocuments'
import { getApiErrorMessage } from '@/lib/apiError'

export function RenameDialog({ documentId, name, onClose, onRenamed }: { documentId: string; name: string; onClose: () => void; onRenamed?: () => void }) {
  const rename = useRenameDocument()
  const [value, setValue] = useState(name)
  return (
    <Dialog
      title="重命名文档"
      onClose={onClose}
      footer={(
        <>
          <Button variant="secondary" onClick={onClose}>取消</Button>
          <Button type="submit" form="rename-document" loading={rename.isPending} disabled={!value.trim()}>保存</Button>
        </>
      )}
    >
      <form
        id="rename-document"
        onSubmit={(event) => {
          event.preventDefault()
          rename.mutate({ documentId, displayName: value }, { onSuccess: () => { onRenamed?.(); onClose() } })
        }}
      >
        <Field label="文件名" error={rename.isError ? getApiErrorMessage(rename.error, '重命名失败') : undefined}>
          <Input autoFocus value={value} onChange={(event) => setValue(event.target.value)} />
        </Field>
      </form>
    </Dialog>
  )
}
