/**
 * 邀请和找回密码邮件里的链接。GoTrue 可能把人带到任意页面（邀请默认回站点根路径），
 * 令牌或错误信息放在 hash（或查询串）里。
 */
function linkParams(search: string, hash: string): URLSearchParams {
  const params = new URLSearchParams(search)
  new URLSearchParams(hash.replace(/^#/, '')).forEach((value, key) => params.set(key, value))
  return params
}

export function readAuthLinkError(search: string, hash: string): string | null {
  return linkParams(search, hash).get('error_description')
}

/** 需要设置密码（或链接已失效）时应当打开的地址；不需要时返回 null。 */
export function resetPasswordRedirect(location: { pathname: string; search: string; hash: string }): string | null {
  if (location.pathname === '/reset-password') return null
  const params = linkParams(location.search, location.hash)
  const type = params.get('type')
  if (type !== 'recovery' && type !== 'invite' && !params.get('error_description')) return null
  return `/reset-password${location.search}${location.hash}`
}
