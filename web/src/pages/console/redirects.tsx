import { Navigate, useParams, useSearchParams } from 'react-router-dom'

export function LegacyUploadRedirect() {
  return <Navigate to="/documents?upload=1" replace />
}

export function LegacyAdminRedirect() {
  return <Navigate to="/configurations" replace />
}

export function LegacyAdminDetailRedirect() {
  const { id } = useParams()
  return <Navigate to={id ? `/configurations/${id}` : '/configurations'} replace />
}

export function LegacyViewerRedirect() {
  const [params] = useSearchParams()
  const doc = params.get('doc')
  return <Navigate to={doc ? `/documents/${doc}` : '/documents'} replace />
}
