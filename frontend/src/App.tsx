import { Component, type ErrorInfo, type ReactNode, Suspense, lazy, useEffect } from 'react'
import { BrowserRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom'
import { AppProvider } from '@/app/state'
import { AppShell } from '@/components/AppShell'
import { RouteFallback } from '@/components/RouteFallback'
import { Button } from '@/components/ui'
import { DataProvider } from '@/data/db'
import { AuthModal } from '@/screens/AuthModal'

const Onboarding = lazy(() => import('@/screens/Onboarding').then((m) => ({ default: m.Onboarding })))
const Dashboard = lazy(() => import('@/screens/Dashboard').then((m) => ({ default: m.Dashboard })))
const Journal = lazy(() => import('@/screens/Journal').then((m) => ({ default: m.Journal })))
const Scan = lazy(() => import('@/screens/scan/Scan').then((m) => ({ default: m.Scan })))
const Chat = lazy(() => import('@/screens/Chat').then((m) => ({ default: m.Chat })))
const Profile = lazy(() => import('@/screens/Profile').then((m) => ({ default: m.Profile })))

export class RouteErrorBoundary extends Component<
  { children: ReactNode },
  { hasError: boolean }
> {
  state = { hasError: false }

  static getDerivedStateFromError(): { hasError: boolean } {
    return { hasError: true }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('Route load failure', error, info.componentStack)
  }

  render() {
    if (!this.state.hasError) return this.props.children
    return (
      <div role="alert" className="mx-auto flex min-h-[50vh] max-w-md flex-col items-center justify-center gap-4 px-6 text-center">
        <p className="text-base font-semibold text-ink-900">Không thể tải trang này.</p>
        <p className="text-sm text-ink-600">Có thể kết nối mạng vừa gián đoạn hoặc ứng dụng vừa cập nhật phiên bản mới.</p>
        <div className="flex flex-wrap justify-center gap-2">
          <Button type="button" onClick={() => this.setState({ hasError: false })}>
            Thử lại
          </Button>
          <Button type="button" variant="secondary" onClick={() => window.location.reload()}>
            Tải lại trang
          </Button>
        </div>
      </div>
    )
  }
}

function ScrollToTop() {
  const { pathname } = useLocation()
  useEffect(() => {
    window.scrollTo({ top: 0, left: 0, behavior: 'instant' })
  }, [pathname])
  return null
}

export function Screens() {
  return (
    <RouteErrorBoundary>
      <Suspense fallback={<RouteFallback full />}>
        <Routes>
          <Route path="/" element={<Onboarding />} />
          <Route path="/onboarding" element={<Navigate to="/" replace />} />
          <Route element={<AppShell />}>
            <Route path="/dashboard" element={<Dashboard />} />
            <Route path="/journal" element={<Journal />} />
            <Route path="/scan" element={<Scan />} />
            <Route path="/chat" element={<Chat />} />
            <Route path="/profile" element={<Profile />} />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Suspense>
    </RouteErrorBoundary>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <ScrollToTop />
      <AppProvider>
        <DataProvider>
          <Screens />
          <AuthModal />
        </DataProvider>
      </AppProvider>
    </BrowserRouter>
  )
}
