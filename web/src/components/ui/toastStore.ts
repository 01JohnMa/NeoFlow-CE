import { create } from 'zustand'

interface ToastItem {
  id: number
  text: string
}

interface ToastState {
  items: ToastItem[]
  push: (text: string) => void
  dismiss: (id: number) => void
}

let nextId = 1

export const useToastStore = create<ToastState>()((set) => ({
  items: [],
  push: (text) => {
    const id = nextId
    nextId += 1
    set((state) => ({ items: [...state.items, { id, text }] }))
    window.setTimeout(() => {
      set((state) => ({ items: state.items.filter((item) => item.id !== id) }))
    }, 3200)
  },
  dismiss: (id) => set((state) => ({ items: state.items.filter((item) => item.id !== id) })),
}))

export function toast(text: string) {
  useToastStore.getState().push(text)
}
