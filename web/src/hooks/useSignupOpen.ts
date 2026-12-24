import { useQuery } from '@tanstack/react-query'
import { supabaseAnonKey, supabaseUrl } from '@/lib/supabase'

/** 服务端是否开放注册。undefined 表示还没读到；读失败按不开放处理。 */
export function useSignupOpen(): boolean | undefined {
  const settings = useQuery({
    queryKey: ['auth-settings'],
    queryFn: async () => {
      const response = await fetch(`${supabaseUrl}/auth/v1/settings`, { headers: { apikey: supabaseAnonKey } })
      if (!response.ok) throw new Error(`auth settings ${response.status}`)
      return await response.json() as { disable_signup?: boolean }
    },
    staleTime: 5 * 60_000,
  })
  if (settings.data) return settings.data.disable_signup === false
  return settings.isError ? false : undefined
}
