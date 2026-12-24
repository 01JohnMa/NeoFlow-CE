import { createClient } from '@supabase/supabase-js'
import { resolveSupabaseUrl } from './supabaseUrl'
import { readAuthLinkError, resetPasswordRedirect } from './authLink'

const rawSupabaseUrl = import.meta.env.VITE_SUPABASE_URL || '/supabase'
export const supabaseUrl = resolveSupabaseUrl(rawSupabaseUrl, window.location.origin)
export const supabaseAnonKey = import.meta.env.VITE_SUPABASE_ANON_KEY || ''

// 必须在 createClient 之前读：客户端初始化会取走并清掉 hash。
export const authLinkError = readAuthLinkError(window.location.search, window.location.hash)
const resetTarget = resetPasswordRedirect(window.location)
if (resetTarget) window.history.replaceState(null, '', resetTarget)

export const supabase = createClient(supabaseUrl, supabaseAnonKey, {
  auth: {
    persistSession: true,
    autoRefreshToken: true,
    detectSessionInUrl: true,
  },
})
