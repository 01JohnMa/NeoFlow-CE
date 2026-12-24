import type { ReactNode } from 'react'
import { Button } from './button'
import { Dialog } from './dialog'

/** 确认框。confirmText 写清会发生什么（“删除”“归档”），不写“确定”。 */
export function Modal({ open, title, message, confirmText, destructive, loading, onClose, onConfirm, children }: {
  open: boolean
  title: string
  message?: string
  confirmText: string
  destructive?: boolean
  loading?: boolean
  onClose: () => void
  onConfirm: () => void
  children?: ReactNode
}) {
  if (!open) return null
  return (
    <Dialog
      title={title}
      onClose={onClose}
      footer={(
        <>
          <Button variant="secondary" onClick={onClose}>取消</Button>
          <Button variant={destructive ? 'destructive' : 'default'} loading={loading} onClick={onConfirm}>{confirmText}</Button>
        </>
      )}
    >
      {message && <p className="text-sm text-text-secondary">{message}</p>}
      {children}
    </Dialog>
  )
}
