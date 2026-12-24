import { lazy, Suspense } from 'react'
import { BrowserRouter, Navigate, Routes, Route } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { MainLayout } from '@/components/layout/MainLayout'
import { AuthLayout } from '@/components/layout/AuthLayout'
import { Login } from '@/pages/Login'
import { LegacyAdminDetailRedirect, LegacyAdminRedirect, LegacyUploadRedirect, LegacyViewerRedirect } from '@/pages/console/redirects'

const Register = lazy(() => import('@/pages/Register').then((m) => ({ default: m.Register })))
const ResetPassword = lazy(() => import('@/pages/ResetPassword').then((m) => ({ default: m.ResetPassword })))
const NotFound = lazy(() => import('@/pages/NotFound').then((m) => ({ default: m.NotFound })))
const ParsePlayground = lazy(() => import('@/pages/ParsePlayground').then((m) => ({ default: m.ParsePlayground })))
const ExtractPlayground = lazy(() => import('@/pages/ExtractPlayground').then((m) => ({ default: m.ExtractPlayground })))
const AdminConfigurationDetailPage = lazy(() => import('@/pages/AdminConfigurationDetail').then((m) => ({ default: m.AdminConfigurationDetailPage })))
const HomePage = lazy(() => import('@/pages/console/HomePage').then((m) => ({ default: m.HomePage })))
const DocumentsPage = lazy(() => import('@/pages/console/DocumentsPage').then((m) => ({ default: m.DocumentsPage })))
const DocumentDetailPage = lazy(() => import('@/pages/console/DocumentDetailPage').then((m) => ({ default: m.DocumentDetailPage })))
const ResultsPage = lazy(() => import('@/pages/console/ResultsPage').then((m) => ({ default: m.ResultsPage })))
const JobsPage = lazy(() => import('@/pages/console/JobsPage').then((m) => ({ default: m.JobsPage })))
const JobDetailPage = lazy(() => import('@/pages/console/JobDetailPage').then((m) => ({ default: m.JobDetailPage })))
const ConfigurationsPage = lazy(() => import('@/pages/console/ConfigurationsPage').then((m) => ({ default: m.ConfigurationsPage })))
const AiDraftPage = lazy(() => import('@/pages/console/AiDraftPage').then((m) => ({ default: m.AiDraftPage })))
const ProfilePage = lazy(() => import('@/pages/console/ProfilePage').then((m) => ({ default: m.ProfilePage })))
const SortPlayground = lazy(() => import('@/pages/SortPlayground').then((m) => ({ default: m.SortPlayground })))

const ReviewPlayground = lazy(() => import('@/pages/ReviewPlayground').then((m) => ({ default: m.ReviewPlayground })))

const ComparePlayground = lazy(() => import('@/pages/ComparePlayground').then((m) => ({ default: m.ComparePlayground })))

const UiGalleryPage = lazy(() => import('@/pages/UiGallery').then((m) => ({ default: m.UiGalleryPage })))

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
      staleTime: 30000,
    },
  },
})

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <Routes>
          <Route element={<AuthLayout />}>
            <Route path="/login" element={<Login />} />
            <Route path="/register" element={<Register />} />
          </Route>

          {/* 带会话访问，不能放在 AuthLayout 下（那里有会话就跳首页）。 */}
          <Route path="/reset-password" element={<Suspense fallback={null}><ResetPassword /></Suspense>} />

          <Route element={<MainLayout />}>
            <Route path="/" element={<HomePage />} />
            <Route path="/documents" element={<DocumentsPage />} />
            <Route path="/documents/:id" element={<DocumentDetailPage />} />
            <Route path="/jobs" element={<JobsPage />} />
            <Route path="/jobs/:id" element={<JobDetailPage />} />
            <Route path="/results" element={<ResultsPage />} />
            <Route path="/parse" element={<ParsePlayground />} />
            <Route path="/parse/history" element={<Navigate to="/jobs?capability=parse" replace />} />
            <Route path="/extract" element={<ExtractPlayground />} />
            <Route path="/extract/history" element={<Navigate to="/jobs?capability=extract" replace />} />
            {/* 两页同一个组件，按 key 区分，换页时不带着上一页的状态。 */}
            <Route path="/classify" element={<SortPlayground key="classify" kind="classify" />} />
            <Route path="/classify/history" element={<Navigate to="/jobs?capability=classify" replace />} />
            <Route path="/split" element={<SortPlayground key="split" kind="split" />} />
            <Route path="/split/history" element={<Navigate to="/jobs?capability=split" replace />} />
            <Route path="/review" element={<ReviewPlayground />} />
            <Route path="/review/history" element={<Navigate to="/jobs?capability=review" replace />} />
            <Route path="/compare" element={<ComparePlayground />} />
            <Route path="/compare/history" element={<Navigate to="/jobs?capability=compare" replace />} />
            <Route path="/configurations" element={<ConfigurationsPage />} />
            <Route path="/configurations/new/ai" element={<AiDraftPage />} />
            <Route path="/configurations/:id" element={<AdminConfigurationDetailPage />} />
            <Route path="/settings/profile" element={<ProfilePage />} />
            <Route path="/ui" element={<UiGalleryPage />} />
            <Route path="/upload" element={<LegacyUploadRedirect />} />
            <Route path="/admin" element={<LegacyAdminRedirect />} />
            <Route path="/admin/configurations/:id" element={<LegacyAdminDetailRedirect />} />
            <Route path="/parse/viewer" element={<LegacyViewerRedirect />} />
            <Route path="*" element={<NotFound />} />
          </Route>
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
  )
}

export default App
