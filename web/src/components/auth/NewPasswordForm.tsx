import { useState } from 'react'
import { authService } from '@/services/auth'
import { getAuthErrorMessage } from '@/lib/authErrors'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Field } from '@/components/ui/field'
import { Notice } from '@/components/ui/notice'

const MIN_LENGTH = 8

export function NewPasswordForm({ submitLabel, onDone }: { submitLabel: string; onDone: () => void }) {
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (password.length < MIN_LENGTH) return setError(`密码至少 ${MIN_LENGTH} 位`)
    if (password !== confirm) return setError('两次输入的密码不一致')
    setError(null)
    setSaving(true)
    const result = await authService.updatePassword(password)
    setSaving(false)
    if (result.error) return setError(getAuthErrorMessage(result.error, '密码没有改成功，请重试'))
    setPassword('')
    setConfirm('')
    onDone()
  }

  return (
    <form onSubmit={submit} className="space-y-5">
      {error && <Notice tone="error">{error}</Notice>}
      <Field label="新密码" hint={`至少 ${MIN_LENGTH} 位`}>
        <Input id="new-password" type="password" autoComplete="new-password" value={password} onChange={(event) => setPassword(event.target.value)} />
      </Field>
      <Field label="再输入一次">
        <Input id="confirm-password" type="password" autoComplete="new-password" value={confirm} onChange={(event) => setConfirm(event.target.value)} />
      </Field>
      <Button type="submit" loading={saving}>{submitLabel}</Button>
    </form>
  )
}
