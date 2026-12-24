import { Suspense } from 'react'
import { Outlet, Navigate } from 'react-router-dom'
import { useAuth } from '@/hooks/useAuth'
import { Logo } from '@/components/ui/logo'

const FIELDS = [
  { label: '试验分期', value: 'II 期', page: 1 },
  { label: '盲法', value: '双盲', page: 1 },
  { label: '试验总设计例数', value: '240', page: 4, active: true },
  { label: '适应症', value: '轻中度高血压', page: 2 },
]

/** 用产品真正做的事当插图：原文里的一句话，对应表里的一个值。内容是编的，不是真实文档。 */
function EvidenceSketch() {
  return (
    <div aria-hidden="true" className="w-full">
      <div className="mr-16 rounded-lg bg-white p-8 text-sm leading-7 text-[#1B2A36] shadow-sm">
        <p className="mb-2 text-base font-semibold">3. 研究设计</p>
        <p>
          这是一项多中心、随机、双盲的 II 期试验。
          <mark className="bg-[#FFE15C] px-0.5 text-inherit">计划入组 240 例受试者</mark>
          ，按 1:1 分到试验组和对照组。
        </p>
      </div>
      <div className="-mt-5 ml-16 overflow-hidden rounded-lg border border-border-default bg-bg-card text-sm shadow-lg">
        {FIELDS.map((field) => (
          <div key={field.label} className={`flex items-center gap-4 border-b border-border-default px-4 py-2.5 last:border-0 ${field.active ? 'bg-evidence' : ''}`}>
            <span className="w-32 shrink-0 text-text-secondary">{field.label}</span>
            <span className="flex-1 font-medium">{field.value}</span>
            <span className="text-xs text-text-secondary">第 {field.page} 页</span>
          </div>
        ))}
      </div>
    </div>
  )
}

export function AuthLayout() {
  const { session } = useAuth()
  if (session) return <Navigate to="/" replace />

  return (
    <div className="grid min-h-screen bg-bg-primary text-text-primary lg:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]">
      <div className="hidden flex-col justify-between bg-bg-secondary p-10 lg:flex">
        <Logo />
        <div className="mx-auto w-full max-w-xl space-y-8 pb-16">
          <p className="text-xl font-semibold">每个值，都能点回原文。</p>
          <EvidenceSketch />
        </div>
        <span />
      </div>
      <div className="flex flex-col items-center justify-center p-6">
        <div className="w-full max-w-sm">
          <Logo size="lg" className="mb-10 lg:hidden" />
          <Suspense fallback={<div className="h-96" />}><Outlet /></Suspense>
        </div>
      </div>
    </div>
  )
}
