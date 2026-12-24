import { useState } from 'react'
import { usePageChrome } from '@/components/layout/pageChrome'
import { useProfile } from '@/hooks/useProfile'
import { useAuthStore, useUIStore } from '@/store/useStore'
import { Button } from '@/components/ui/button'
import { DescriptionList } from '@/components/ui/description-list'
import { Field } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { SectionTitle } from '@/components/ui/panel'
import { Segmented } from '@/components/ui/tabs'
import { ApiAlert } from '@/components/console/feedback'
import { NewPasswordForm } from '@/components/auth/NewPasswordForm'
import { toast } from '@/components/ui/toastStore'
import { getApiErrorMessage } from '@/lib/apiError'

const CRUMBS = [{ label: '个人设置' }]
const THEMES = [{ value: 'light', label: '浅色' }, { value: 'dark', label: '深色' }, { value: 'system', label: '跟随系统' }] as const

const ROLE_LABELS: Record<string, string> = {
  super_admin: '超级管理员',
  tenant_admin: '租户管理员',
  user: '成员',
}

export function ProfilePage() {
  const { profile, updateProfile } = useProfile()
  const user = useAuthStore((state) => state.user)
  const { theme, setTheme } = useUIStore()
  const [name, setName] = useState<string | null>(null)
  const [error, setError] = useState<unknown>(null)
  usePageChrome('个人设置', CRUMBS)

  const displayName = name ?? profile?.display_name ?? ''

  const save = async () => {
    setError(null)
    try {
      await updateProfile({ display_name: displayName.trim() })
      toast('显示名已保存')
      setName(null)
    } catch (cause) {
      setError(cause)
    }
  }

  return (
    <div className="max-w-xl divide-y divide-border-default">
      <section className="space-y-5 pb-8">
        <SectionTitle>账户</SectionTitle>
        <DescriptionList items={[
          { term: '邮箱', value: user?.email },
          { term: '租户', value: profile && (profile.tenant_name || '未绑定') },
          { term: '角色', value: ROLE_LABELS[profile?.role || ''] || profile?.role },
        ]} />
        <form className="space-y-5" onSubmit={(event) => { event.preventDefault(); void save() }}>
          <Field label="显示名" hint="会显示在导航栏"><Input value={displayName} onChange={(event) => setName(event.target.value)} /></Field>
          {error ? <ApiAlert error={error} fallback={getApiErrorMessage(error, '保存失败')} /> : null}
          <Button type="submit" variant="secondary">保存显示名</Button>
        </form>
      </section>
      <section className="space-y-3 py-8">
        <SectionTitle>主题</SectionTitle>
        <Segmented label="主题" options={THEMES} value={theme} onChange={setTheme} />
      </section>
      <section className="space-y-3 pt-8">
        <SectionTitle>修改密码</SectionTitle>
        <NewPasswordForm submitLabel="修改密码" onDone={() => toast('密码已修改')} />
      </section>
    </div>
  )
}
