import { useEffect } from 'react'
import { useToastStore } from './toastStore'

export function ToastRegion() {
  const items = useToastStore((state) => state.items)
  const dismiss = useToastStore((state) => state.dismiss)
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.altKey && event.key.toLowerCase() === 't') dismiss(items[0]?.id)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [dismiss, items])
  if (!items.length) return null
  return (
    <div aria-live="polite" className="fixed bottom-4 right-4 z-50 flex w-80 flex-col gap-2">
      {items.map((item) => (
        <button key={item.id} type="button" className="rounded bg-text-primary px-4 py-2.5 text-left text-sm text-bg-primary shadow-lg" onClick={() => dismiss(item.id)}>
          {item.text}
        </button>
      ))}
    </div>
  )
}
