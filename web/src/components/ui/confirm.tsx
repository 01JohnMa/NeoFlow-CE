import { useConfirmStore } from './confirmStore'
import { Modal } from './modal'

/** 放在布局里一次，confirm() 弹出的框由它显示。 */
export function ConfirmRegion() {
  const { request, settle } = useConfirmStore()
  if (!request) return null
  return <Modal open title={request.title} message={request.message} confirmText={request.confirmText} destructive={request.destructive} onClose={() => settle(false)} onConfirm={() => settle(true)} />
}
