import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'
import type { LucideIcon } from 'lucide-react'

/** 首页上一项能力的入口：整张卡是一个链接。children 是上面的示意图，只给眼睛看。 */
export function EntryCard({ to, icon: Icon, title, summary, children }: {
  to: string
  icon: LucideIcon
  title: string
  summary: string
  children: ReactNode
}) {
  return (
    <Link to={to} className="block overflow-hidden rounded-lg border border-border-default bg-bg-card hover:border-primary-600">
      {/* 手机上不放图，不然最近的内容会被挤到下一屏 */}
      <div aria-hidden="true" className="hidden aspect-[560/196] overflow-hidden bg-bg-secondary sm:block">{children}</div>
      <div className="space-y-1 p-4">
        <p className="flex items-center gap-2 text-base font-semibold">
          <Icon className="h-[18px] w-[18px] shrink-0 text-primary-700" strokeWidth={1.75} aria-hidden="true" />
          {title}
        </p>
        <p className="text-sm text-text-secondary">{summary}</p>
      </div>
    </Link>
  )
}
