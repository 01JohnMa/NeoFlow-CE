import { useCallback } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { AiTemplateWizard } from '@/components/admin/AiTemplateWizard'
import { usePageChrome } from '@/components/layout/pageChrome'
import { useProfileStore } from '@/store/useStore'
import { Forbidden, UnboundTenant } from '@/components/console/feedback'
import { readDraftingSessionId, writeDraftingSessionId } from '@/lib/draftingSession'

const CRUMBS = [{ label: '模板', to: '/configurations' }, { label: '用样例草拟' }]

export function AiDraftPage() {
  const navigate = useNavigate()
  const profile = useProfileStore((state) => state.profile)
  const isAdmin = profile?.role === 'tenant_admin' || profile?.role === 'super_admin'
  const [params, setParams] = useSearchParams()
  usePageChrome('用样例草拟', CRUMBS)

  const onSessionChange = useCallback((sessionId: string | null) => {
    setParams((prev) => new URLSearchParams(writeDraftingSessionId(prev.toString(), sessionId)), { replace: true })
  }, [setParams])

  if (profile && !isAdmin) return <Forbidden />
  if (profile && !profile.tenant_id) return <UnboundTenant />

  return (
    <div className="max-w-3xl">
      <AiTemplateWizard
        initialSessionId={readDraftingSessionId(params.toString())}
        onSessionChange={onSessionChange}
        onCommitted={(configurationId) => navigate(`/configurations/${configurationId}`)}
      />
    </div>
  )
}
