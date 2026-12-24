import { create } from 'zustand'

export interface ConfirmRequest {
  title: string
  message?: string
  confirmText: string
  destructive?: boolean
}

interface ConfirmState {
  request: (ConfirmRequest & { resolve: (ok: boolean) => void }) | null
  settle: (ok: boolean) => void
}

export const useConfirmStore = create<ConfirmState>()((set, get) => ({
  request: null,
  settle: (ok) => {
    get().request?.resolve(ok)
    set({ request: null })
  },
}))

/** 代替浏览器自带的确认框：if (!(await confirm({ … }))) return */
export function confirm(request: ConfirmRequest): Promise<boolean> {
  useConfirmStore.getState().settle(false)
  return new Promise((resolve) => useConfirmStore.setState({ request: { ...request, resolve } }))
}
