import { Loader2 } from 'lucide-react'
import { cn } from '@/lib/utils'

export function Spinner({ className }: { className?: string }) {
  return <Loader2 className={cn('h-5 w-5 animate-spin text-text-muted', className)} role="status" aria-label="加载中" />
}

export function PageLoader() {
  return <div className="flex min-h-screen items-center justify-center"><Spinner /></div>
}
