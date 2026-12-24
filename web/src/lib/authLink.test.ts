import { describe, expect, it } from 'vitest'
import { readAuthLinkError, resetPasswordRedirect } from './authLink'

describe('邮件链接', () => {
  it('邀请和找回链接落在别的页面时转到设置密码页，令牌保留在 hash 里', () => {
    for (const type of ['invite', 'recovery']) {
      expect(resetPasswordRedirect({ pathname: '/', search: '', hash: `#access_token=a&type=${type}` }))
        .toBe(`/reset-password#access_token=a&type=${type}`)
    }
  })
  it('普通地址和已经在设置密码页时不跳转', () => {
    expect(resetPasswordRedirect({ pathname: '/documents', search: '?page=2', hash: '' })).toBeNull()
    expect(resetPasswordRedirect({ pathname: '/', search: '', hash: '#access_token=a&type=signup' })).toBeNull()
    expect(resetPasswordRedirect({ pathname: '/reset-password', search: '', hash: '#type=recovery' })).toBeNull()
  })
  it('过期链接的错误从 hash 或查询串里读', () => {
    expect(readAuthLinkError('', '#error=access_denied&error_description=Email+link+is+invalid+or+has+expired'))
      .toBe('Email link is invalid or has expired')
    expect(readAuthLinkError('?error_description=x', '')).toBe('x')
    expect(resetPasswordRedirect({ pathname: '/', search: '', hash: '#error_description=x' })).toBe('/reset-password#error_description=x')
  })
})
