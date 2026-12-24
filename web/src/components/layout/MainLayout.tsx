import { Suspense } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import {
  Files, House, LayoutTemplate, ListTree, LogOut, Moon, Settings, Sun, Table2,
} from 'lucide-react'
import { CAPABILITIES } from '@/config/capabilities'
import { useAuth, useRequireAuth } from '@/hooks/useAuth'
import { usePrefetchProfile } from '@/hooks/useProfile'
import { useAuthStore, useProfileStore, useUIStore } from '@/store/useStore'
import { AppShell, PageBody, PageHeader, type NavItem } from '@/components/ui/app-shell'
import { RowsSkeleton } from '@/components/ui/empty-state'
import { PageLoader } from '@/components/ui/spinner'
import { useChromeStore } from './pageChrome'

const HOME: NavItem = { name: '工作台', href: '/', icon: House }
/** 处理完之后查东西：原件、汇总结果、模板和过程记录。模板只有管理员能看。 */
const DOCUMENTS: NavItem = { name: '文档', href: '/documents', icon: Files }
const RESULTS: NavItem = { name: '抽取结果', href: '/results', icon: Table2 }
const TEMPLATES: NavItem = { name: '模板', href: '/configurations', icon: LayoutTemplate }
const JOBS: NavItem = { name: '任务记录', href: '/jobs', icon: ListTree }
const FILL = ['/parse', '/extract', '/classify', '/split', '/review', '/compare']

export function MainLayout() {
  const { isLoading, isAuthenticated } = useRequireAuth()
  const { pathname } = useLocation()
  const { sidebarOpen, setSidebarOpen, theme, setTheme } = useUIStore()
  const { user } = useAuthStore()
  const { profile } = useProfileStore()
  const { signOut } = useAuth()
  const { title, crumbs, actions } = useChromeStore()
  const isAdmin = profile?.role === 'tenant_admin' || profile?.role === 'super_admin'
  const fill = FILL.includes(pathname) || pathname.startsWith('/documents/') || pathname.startsWith('/jobs/')

  usePrefetchProfile()

  if (isLoading) return <PageLoader />
  if (!isAuthenticated) return null

  return (
    <AppShell
      home="工作台"
      nav={[
        [HOME],
        CAPABILITIES,
        [DOCUMENTS, RESULTS, ...(isAdmin ? [TEMPLATES] : []), JOBS],
      ]}
      open={sidebarOpen}
      onOpenChange={setSidebarOpen}
      account={{
        name: profile?.display_name || user?.email || '当前用户',
        detail: profile ? profile.tenant_name || '未绑定租户' : '',
        items: [
          { label: '个人设置', icon: <Settings className="h-4 w-4" />, to: '/settings/profile' },
          theme === 'dark'
            ? { label: '切换到浅色', icon: <Sun className="h-4 w-4" />, onSelect: () => setTheme('light') }
            : { label: '切换到深色', icon: <Moon className="h-4 w-4" />, onSelect: () => setTheme('dark') },
          null,
          { label: '退出登录', icon: <LogOut className="h-4 w-4" />, onSelect: () => void signOut() },
        ],
      }}
    >
      <PageHeader title={title} crumbs={crumbs} actions={actions} />
      <PageBody fill={fill}>
        {/* 页面按路由分包；外框先在，占位只出现在内容区，避免整屏跳动。 */}
        <Suspense fallback={<div className={fill ? 'p-4' : undefined}><RowsSkeleton /></div>}>
          <Outlet />
        </Suspense>
      </PageBody>
    </AppShell>
  )
}
