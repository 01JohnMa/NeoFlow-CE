import { useState } from 'react'
import { Check, Copy } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Segmented } from '@/components/ui/tabs'
import { toast } from '@/components/ui/toastStore'

const LANGUAGES = [{ value: 'python', label: 'Python' }, { value: 'javascript', label: 'JavaScript' }, { value: 'curl', label: 'cURL' }] as const

export function CodeTabs({ snippets }: { snippets: { curl: string; python: string; javascript: string } }) {
  const [tab, setTab] = useState<'python' | 'javascript' | 'curl'>('python')
  const [copied, setCopied] = useState(false)
  const text = snippets[tab]
  const copy = async () => {
    await navigator.clipboard.writeText(text)
    setCopied(true)
    toast('调用代码已复制')
    window.setTimeout(() => setCopied(false), 1200)
  }
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center gap-2 px-5 py-4">
        <Segmented label="语言" options={LANGUAGES} value={tab} onChange={setTab} />
        <Button variant="secondary" className="ml-auto" onClick={() => void copy()}>
          {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}复制
        </Button>
      </div>
      <pre className="min-h-0 flex-1 overflow-auto px-5 pb-6 font-mono text-xs">{text}</pre>
    </div>
  )
}
