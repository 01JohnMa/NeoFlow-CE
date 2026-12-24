import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useAuth } from '@/hooks/useAuth'
import { getAuthErrorMessage } from '@/lib/authErrors'
import { authService } from '@/services/auth'
import { useSignupOpen } from '@/hooks/useSignupOpen'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Field } from '@/components/ui/field'
import { Notice } from '@/components/ui/notice'

export function Login() {
  const { signIn, isLoading } = useAuth()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [forgot, setForgot] = useState(false)
  const [sent, setSent] = useState(false)
  const [sending, setSending] = useState(false)
  const signupOpen = useSignupOpen()

  const switchView = (next: boolean) => {
    setForgot(next)
    setSent(false)
    setError(null)
  }

  const handleReset = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)
    if (!email) return setError('请输入邮箱')
    setSending(true)
    const result = await authService.resetPassword(email)
    setSending(false)
    if (result.error) return setError('发送失败，请联系管理员。')
    setSent(true)
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)

    if (!email || !password) {
      setError('请输入邮箱和密码')
      return
    }

    try {
      await signIn(email, password)
    } catch (err) {
      console.error('登录错误:', err)
      const errorMessage = getAuthErrorMessage(err, '登录失败，请重试')
      setError(errorMessage)
    }
  }

  return (
    <>
      <h1 className="text-lg font-semibold">{forgot ? '找回密码' : '登录'}</h1>
      <form onSubmit={forgot ? handleReset : handleSubmit} className="mt-6 space-y-5">
        {error && <Notice tone="error">{error}</Notice>}
        <Field label="邮箱">
          <Input type="email" autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} />
        </Field>
        {!forgot && (
          <Field label="密码">
            <Input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
          </Field>
        )}
        {sent && <Notice>如果这个邮箱有账户，重置链接会发到该邮箱。</Notice>}
        <Button type="submit" className="w-full" loading={forgot ? sending : isLoading}>
          {forgot ? '发送重置链接' : '登录'}
        </Button>
      </form>
      <div className="mt-5 flex items-center justify-between text-sm">
        <Button variant="link" onClick={() => switchView(!forgot)}>{forgot ? '返回登录' : '忘记密码'}</Button>
        {signupOpen && <Link to="/register" className="font-medium text-primary-700 hover:underline">注册账户</Link>}
      </div>
    </>
  )
}
