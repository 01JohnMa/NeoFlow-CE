import { Link, useNavigate } from 'react-router-dom'
import { useAuth } from '@/hooks/useAuth'
import { authLinkError } from '@/lib/supabase'
import { NewPasswordForm } from '@/components/auth/NewPasswordForm'
import { buttonClass } from '@/components/ui/button'
import { Logo } from '@/components/ui/logo'
import { Spinner } from '@/components/ui/spinner'
import { toast } from '@/components/ui/toastStore'
import { cn } from '@/lib/utils'

export function ResetPassword() {
  const { session, isLoading, user } = useAuth()
  const navigate = useNavigate()

  return (
    <main className="flex min-h-screen flex-col items-center justify-center bg-bg-primary p-6 text-text-primary">
      <div className="w-full max-w-sm">
        <Logo size="lg" className="mb-10" />
        {isLoading ? <Spinner /> : authLinkError || !session ? (
          <>
            <h1 className="text-lg font-semibold">链接无效或已过期</h1>
            <p role="alert" className="mt-2 text-sm text-text-secondary">请在登录页点“忘记密码”重新申请；邀请链接请联系管理员重发。</p>
            <Link to="/login" className={cn(buttonClass({ variant: 'secondary' }), 'mt-6')}>去登录页</Link>
          </>
        ) : (
          <>
            <h1 className="text-lg font-semibold">设置密码</h1>
            <p className="mb-6 mt-1 break-all text-sm text-text-secondary">{user?.email}</p>
            <NewPasswordForm submitLabel="保存并进入" onDone={() => { toast('密码已设置'); navigate('/', { replace: true }) }} />
          </>
        )}
      </div>
    </main>
  )
}
