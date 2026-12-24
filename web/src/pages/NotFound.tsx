import { Link } from 'react-router-dom'
import { usePageChrome } from '@/components/layout/pageChrome'
import { EmptyState } from '@/components/ui/empty-state'
import { buttonClass } from '@/components/ui/button'

export function NotFound() {
  usePageChrome('页面不存在', [{ label: '页面不存在' }])
  return (
    <EmptyState
      title="页面不存在"
      body="地址可能输错了，或者这个页面已经移除。"
      action={<Link to="/" className={buttonClass()}>回到工作台</Link>}
    />
  )
}
