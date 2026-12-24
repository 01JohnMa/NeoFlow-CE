import { useLayoutEffect, useMemo, type ReactNode } from 'react'
import { create } from 'zustand'
import type { Crumb } from '@/components/ui/app-shell'

export type { Crumb }

interface ChromeState {
  title: string
  crumbs: Crumb[]
  actions: ReactNode
  setChrome: (chrome: { title: string; crumbs: Crumb[]; actions?: ReactNode }) => void
  clear: () => void
}

export const useChromeStore = create<ChromeState>()((set) => ({
  title: '',
  crumbs: [],
  actions: null,
  setChrome: ({ title, crumbs, actions }) => set({ title, crumbs, actions: actions ?? null }),
  clear: () => set({ title: '', crumbs: [], actions: null }),
}))

export function usePageChrome(title: string, crumbs: Crumb[], actions?: ReactNode) {
  const setChrome = useChromeStore((state) => state.setChrome)
  const clear = useChromeStore((state) => state.clear)
  const crumbKey = useMemo(() => crumbs.map((crumb) => `${crumb.label}:${crumb.to ?? ''}`).join('|'), [crumbs])

  useLayoutEffect(() => {
    setChrome({ title, crumbs, actions })
    return () => clear()
  }, [title, crumbKey, crumbs, actions, setChrome, clear])
}
