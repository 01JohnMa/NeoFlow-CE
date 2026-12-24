import { supabase } from '@/lib/supabase'
import { api } from './api'
import type { AuthChangeEvent, User, Session } from '@supabase/supabase-js'

export interface AuthResponse {
  user: User | null
  session: Session | null
  error: Error | null
}

export interface SignUpOptions {
  email: string
  password: string
  displayName?: string
}

const PENDING_DISPLAY_NAME_KEY = 'neoflow_pending_display_name'

function cachePendingProfile(displayName?: string) {
  if (displayName) {
    localStorage.setItem(PENDING_DISPLAY_NAME_KEY, displayName)
  }
}

export function getPendingProfile(): { displayName?: string } {
  return {
    displayName: localStorage.getItem(PENDING_DISPLAY_NAME_KEY) || undefined,
  }
}

export function clearPendingProfile() {
  localStorage.removeItem('neoflow_pending_tenant_id')
  localStorage.removeItem(PENDING_DISPLAY_NAME_KEY)
}

export const authService = {
  // Sign up with email/password. Tenant scope is assigned by the integrating platform.
  async signUp(options: SignUpOptions): Promise<AuthResponse> {
    const { email, password, displayName } = options

    const { data, error } = await supabase.auth.signUp({
      email,
      password,
      options: {
        data: {
          display_name: displayName || email,
        }
      }
    })

    if (!error && data.user && displayName) {
      if (data.session) {
        try {
          await api.put('/tenants/me/profile', { display_name: displayName })
        } catch {
          cachePendingProfile(displayName)
        }
      } else {
        cachePendingProfile(displayName)
      }
    }

    return {
      user: data.user,
      session: data.session,
      error: error as Error | null,
    }
  },

  async signIn(email: string, password: string): Promise<AuthResponse> {
    const { data, error } = await supabase.auth.signInWithPassword({
      email,
      password,
    })
    return {
      user: data.user,
      session: data.session,
      error: error as Error | null,
    }
  },

  async signOut(): Promise<{ error: Error | null }> {
    const { error } = await supabase.auth.signOut()
    return { error: error as Error | null }
  },

  async getSession(): Promise<{ session: Session | null; error: Error | null }> {
    const { data, error } = await supabase.auth.getSession()
    return {
      session: data.session,
      error: error as Error | null,
    }
  },

  async getUser(): Promise<{ user: User | null; error: Error | null }> {
    const { data, error } = await supabase.auth.getUser()
    return {
      user: data.user,
      error: error as Error | null,
    }
  },

  async refreshSession(): Promise<AuthResponse> {
    const { data, error } = await supabase.auth.refreshSession()
    return {
      user: data.user,
      session: data.session,
      error: error as Error | null,
    }
  },

  async resetPassword(email: string): Promise<{ error: Error | null }> {
    const { error } = await supabase.auth.resetPasswordForEmail(email, {
      redirectTo: `${window.location.origin}/reset-password`,
    })
    return { error: error as Error | null }
  },

  async updatePassword(newPassword: string): Promise<{ error: Error | null }> {
    const { error } = await supabase.auth.updateUser({
      password: newPassword,
    })
    return { error: error as Error | null }
  },

  onAuthStateChange(callback: (event: AuthChangeEvent, session: Session | null) => void) {
    return supabase.auth.onAuthStateChange((event: AuthChangeEvent, session: Session | null) => {
      callback(event, session)
    })
  },
}
