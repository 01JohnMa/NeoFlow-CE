import { createContext, useContext, useEffect, type ReactNode } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { ChevronRight, ChevronsUpDown, Menu as MenuIcon, PanelLeft, UserRound, type LucideIcon } from 'lucide-react'
import { cn } from '@/lib/utils'
import { Button } from './button'
import { ConfirmRegion } from './confirm'
import { Logo, LogoMark } from './logo'
import { Menu, type MenuItem } from './menu'
import { ToastRegion } from './toast'

export interface NavItem {
  name: string
  href: string
  icon: LucideIcon
  /** 名称右边的小字，例如“即将推出”。 */
  note?: string
}

export interface Crumb {
  label: string
  to?: string
}

const DESKTOP = 768
const isCurrent = (pathname: string, href: string) =>
  href === '/' ? pathname === '/' : pathname === href || pathname.startsWith(`${href}/`)

const OpenNav = createContext<() => void>(() => {})

/** 整个应用的外框：左边导航，右边一张内容页。控制台和管理台用同一个，只换导航内容。
 * children 从上到下放 PageHeader 和 PageBody。 */
export function AppShell({ suffix, home, nav, account, open, onOpenChange, children }: {
  /** 标志后面写是哪个界面；主控制台不写。 */
  suffix?: string
  /** 首页的名称，给读屏用。 */
  home: string
  /** 每组之间画一条分隔线。 */
  nav: NavItem[][]
  account: { name: string; detail?: string; items: (MenuItem | null)[] }
  open: boolean
  onOpenChange: (open: boolean) => void
  children: ReactNode
}) {
  const { pathname } = useLocation()

  useEffect(() => {
    // 桌面上侧栏是固定布局，只有手机的抽屉需要用 Esc 关掉。
    if (!open) return
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented && window.innerWidth < DESKTOP) onOpenChange(false)
    }
    window.addEventListener('keydown', handleEscape)
    return () => window.removeEventListener('keydown', handleEscape)
  }, [onOpenChange, open])

  const link = ({ name, href, icon: Icon, note }: NavItem) => {
    const active = isCurrent(pathname, href)
    return (
      <Link
        key={href}
        to={href}
        aria-current={active ? 'page' : undefined}
        aria-label={name}
        title={open ? undefined : name}
        className={cn(
          'flex h-9 items-center gap-3 rounded px-3 text-sm',
          active ? 'bg-bg-card font-medium text-text-primary shadow-sm' : 'text-text-secondary hover:bg-bg-hover hover:text-text-primary',
          !open && 'justify-center px-0',
        )}
        onClick={() => { if (window.innerWidth < DESKTOP) onOpenChange(false) }}
      >
        <Icon className={cn('h-[18px] w-[18px] shrink-0', active && 'text-primary-700')} strokeWidth={1.75} aria-hidden="true" />
        {open && name}
        {open && note && <span className="ml-auto text-xs text-text-muted">{note}</span>}
      </Link>
    )
  }

  return (
    <div className="h-screen overflow-hidden bg-bg-secondary text-text-primary">
      {open && <div aria-hidden="true" className="fixed inset-0 z-30 bg-black/40 md:hidden" onClick={() => onOpenChange(false)} />}
      <aside className={cn(
        'fixed left-0 top-0 z-40 flex h-screen flex-col bg-bg-secondary px-2.5 transition-[width,transform] duration-150',
        open ? 'w-[216px] translate-x-0' : '-translate-x-full md:w-[60px] md:translate-x-0',
      )}>
        <div className={cn('flex h-14 items-center', open ? 'justify-between pl-2' : 'justify-center')}>
          {open && <Link to="/" className="flex" aria-label={`NeoFlow ${home}`}><Logo suffix={suffix} /></Link>}
          <Button variant="ghost" size="icon-sm" className="group" aria-label={open ? '收起导航' : '展开导航'} title={open ? undefined : '展开导航'} aria-expanded={open} onClick={() => onOpenChange(!open)}>
            {/* 收起时平常显示标志，指上去或用键盘停在上面才变成展开图标 */}
            {!open && <LogoMark className="group-hover:hidden group-focus-visible:hidden" />}
            <PanelLeft className={cn('h-[18px] w-[18px]', !open && 'hidden group-hover:block group-focus-visible:block')} strokeWidth={1.75} />
          </Button>
        </div>
        <nav aria-label="主导航" className="flex-1 space-y-0.5 overflow-y-auto py-2">
          {nav.map((group, index) => (
            <div key={group[0]?.href ?? index} className={cn('space-y-0.5', index > 0 && '!mt-3 border-t border-border-default pt-3')}>{group.map(link)}</div>
          ))}
        </nav>
        <div className="py-2.5">
          <Menu
            label="账户菜单"
            side="top"
            align="start"
            triggerProps={{ size: 'default', className: cn('h-auto w-full gap-3 py-1.5 text-left font-normal', open ? 'justify-start px-3' : 'px-0') }}
            trigger={(
              <>
                <UserRound className="h-[18px] w-[18px] shrink-0 text-text-secondary" strokeWidth={1.75} aria-hidden="true" />
                {open && (
                  <>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-text-primary">{account.name}</span>
                      {account.detail !== undefined && <span className="block min-h-[18px] truncate text-xs text-text-muted">{account.detail}</span>}
                    </span>
                    <ChevronsUpDown className="h-4 w-4 shrink-0 text-text-muted" aria-hidden="true" />
                  </>
                )}
              </>
            )}
            items={account.items}
          />
        </div>
      </aside>
      <div className={cn('flex h-screen flex-col transition-[margin] duration-150 md:py-2 md:pr-2', open ? 'md:ml-[216px]' : 'md:ml-[60px]')}>
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-bg-primary md:rounded-lg md:border md:border-border-default">
          <OpenNav.Provider value={() => onOpenChange(true)}>{children}</OpenNav.Provider>
        </div>
      </div>
      <ToastRegion />
      <ConfirmRegion />
    </div>
  )
}

/** 页头：最后一级是页面标题，前面的是能点回去的上级。右侧放这一页的主操作。 */
export function PageHeader({ title, crumbs = [], actions }: { title: string; crumbs?: Crumb[]; actions?: ReactNode }) {
  const openNav = useContext(OpenNav)
  const parents = crumbs.slice(0, -1).filter((crumb) => crumb.to)
  return (
    <header className="flex min-h-16 shrink-0 items-center justify-between gap-4 px-4 py-3 md:px-8">
      <div className="flex min-w-0 items-center gap-1.5">
        <Button variant="ghost" size="icon-sm" className="-ml-2 md:hidden" aria-label="打开导航" onClick={openNav}>
          <MenuIcon className="h-5 w-5" />
        </Button>
        {parents.map((crumb) => (
          <span key={crumb.label} className="hidden shrink-0 items-center gap-1.5 text-sm sm:flex">
            <Link to={crumb.to!} className="text-text-secondary hover:text-text-primary hover:underline">{crumb.label}</Link>
            <ChevronRight className="h-4 w-4 text-text-muted" aria-hidden="true" />
          </span>
        ))}
        <h1 className="truncate text-lg font-semibold">{crumbs[crumbs.length - 1]?.label || title}</h1>
      </div>
      {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
    </header>
  )
}

/** 页头下面的内容。fill 用于自己管滚动的工作台页面（解析、文档详情）。 */
// relative：把只给读屏的隐藏文字留在滚动区里，否则会把整个页面撑高
export function PageBody({ fill, className, children }: { fill?: boolean; className?: string; children: ReactNode }) {
  return <main className={cn('relative min-h-0 flex-1', fill ? 'overflow-hidden' : 'overflow-auto px-4 pb-6 pt-1 md:px-8', className)}>{children}</main>
}
