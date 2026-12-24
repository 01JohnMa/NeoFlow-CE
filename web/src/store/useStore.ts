import { create } from 'zustand'
import { persist } from 'zustand/middleware'
import type { User, Session } from '@supabase/supabase-js'

export interface UserProfile {
  user_id: string
  tenant_id: string | null
  tenant_name: string | null
  tenant_code: string | null
  role: 'super_admin' | 'tenant_admin' | 'user'
  display_name: string | null
}

export interface Template {
  id: string
  name: string
  code: string
  description?: string
  is_active?: boolean
}

interface AuthState {
  user: User | null
  session: Session | null
  isLoading: boolean
  setUser: (user: User | null) => void
  setSession: (session: Session | null) => void
  setLoading: (loading: boolean) => void
  reset: () => void
}

interface ProfileState {
  profile: UserProfile | null
  templates: Template[]
  isLoading: boolean
  setProfile: (profile: UserProfile | null) => void
  setTemplates: (templates: Template[]) => void
  setLoading: (loading: boolean) => void
  reset: () => void
}

export type ThemeChoice = 'light' | 'dark' | 'system'

interface UIState {
  sidebarOpen: boolean
  theme: ThemeChoice
  setSidebarOpen: (open: boolean) => void
  setTheme: (theme: ThemeChoice) => void
}

export const useAuthStore = create<AuthState>()((set) => ({
  user: null,
  session: null,
  isLoading: true,
  setUser: (user) => set({ user }),
  setSession: (session) => set({ session }),
  setLoading: (isLoading) => set({ isLoading }),
  reset: () => set({ user: null, session: null, isLoading: false }),
}))

export const useProfileStore = create<ProfileState>()((set) => ({
  profile: null,
  templates: [],
  isLoading: false,
  setProfile: (profile) => set({ profile }),
  setTemplates: (templates) => set({ templates }),
  setLoading: (isLoading) => set({ isLoading }),
  reset: () => set({ profile: null, templates: [], isLoading: false }),
}))

const isMobile = () => typeof window !== 'undefined' && window.innerWidth < 768

export const useUIStore = create<UIState>()(
  persist(
    (set) => ({
      sidebarOpen: !isMobile(),
      theme: 'light',
      setSidebarOpen: (open) => set({ sidebarOpen: open }),
      setTheme: (theme) => set({ theme }),
    }),
    {
      name: 'ui-storage',
      onRehydrateStorage: () => (state) => {
        if (state && isMobile()) {
          state.setSidebarOpen(false)
        }
      },
    }
  )
)
