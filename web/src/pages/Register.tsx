import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { useAuth } from '@/hooks/useAuth'
import { useSignupOpen } from '@/hooks/useSignupOpen'
import { getAuthErrorMessage } from '@/lib/authErrors'
import { Button, buttonClass } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Field } from '@/components/ui/field'
import { Notice } from '@/components/ui/notice'
import { cn } from '@/lib/utils'

export function Register() {
  const { signUp, isLoading } = useAuth()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [success, setSuccess] = useState(false)
  const signupOpen = useSignupOpen()

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)

    if (!email || !password) {
      setError('请输入邮箱和密码')
      return
    }

    if (password.length < 6) {
      setError('密码至少 6 位')
      return
    }

    if (password !== confirmPassword) {
      setError('两次输入的密码不一致')
      return
    }

    try {
      const result = await signUp(email, password, displayName || undefined)
      if (!result.session) {
        setSuccess(true)
      }
    } catch (err) {
      setError(getAuthErrorMessage(err, '注册失败，请重试'))
    }
  }

  if (signupOpen === false) return <Navigate to="/login" replace />
  if (signupOpen === undefined) return null

  if (success) {
    return (
      <>
        <h1 className="text-lg font-semibold">去邮箱完成注册</h1>
        <p className="mt-2 text-sm text-text-secondary">验证邮件已发到 {email}，点开里面的链接就能登录。</p>
        <Link to="/login" className={cn(buttonClass({ variant: 'secondary' }), 'mt-6')}>返回登录</Link>
      </>
    )
  }

  return (
    <>
      <h1 className="text-lg font-semibold">注册账户</h1>
      <form onSubmit={handleSubmit} className="mt-6 space-y-5">
        {error && <Notice tone="error">{error}</Notice>}
        <Field label="邮箱" required>
          <Input type="email" autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} required />
        </Field>
        <Field label="姓名" hint="可以不填，之后能改">
          <Input autoComplete="name" value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
        </Field>
        <Field label="密码" hint="至少 6 位" required>
          <Input type="password" autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} required />
        </Field>
        <Field label="再输入一次密码" required>
          <Input type="password" autoComplete="new-password" value={confirmPassword} onChange={(e) => setConfirmPassword(e.target.value)} required />
        </Field>
        <Button type="submit" className="w-full" loading={isLoading}>注册</Button>
      </form>
      <p className="mt-5 text-sm text-text-secondary">已有账户？<Link to="/login" className="font-medium text-primary-700 hover:underline">去登录</Link></p>
    </>
  )
}
