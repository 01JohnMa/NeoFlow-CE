import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App'
import { useUIStore, type ThemeChoice } from '@/store/useStore'
import { resolveTheme } from '@/lib/theme'

function applyTheme(theme: ThemeChoice) {
  const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches
  document.documentElement.dataset.theme = resolveTheme(theme, prefersDark)
}

applyTheme(useUIStore.getState().theme)
useUIStore.subscribe((state) => applyTheme(state.theme))
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
  applyTheme(useUIStore.getState().theme)
})

// 发版后旧页面引用的分包已经不在，刷新拿新的入口；十秒内只刷一次，免得分包一直取不到时反复刷新。
window.addEventListener('vite:preloadError', (event) => {
  const last = Number(sessionStorage.getItem('chunk-reload-at'))
  if (Date.now() - last < 10_000) return
  sessionStorage.setItem('chunk-reload-at', String(Date.now()))
  event.preventDefault()
  window.location.reload()
})

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
