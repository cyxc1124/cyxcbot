import { Component, Suspense, type PropsWithChildren } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import { PageLoading } from './LoadingSpinner'

type RouteBoundaryProps = PropsWithChildren<{ pathname: string }>
type RouteBoundaryState = { pathname: string; failed: boolean }

class RouteBoundary extends Component<RouteBoundaryProps, RouteBoundaryState> {
  state: RouteBoundaryState = { pathname: this.props.pathname, failed: false }

  static getDerivedStateFromProps(
    { pathname }: RouteBoundaryProps,
    state: RouteBoundaryState,
  ): RouteBoundaryState | null {
    return pathname === state.pathname ? null : { pathname, failed: false }
  }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  render() {
    if (this.state.failed) {
      return (
        <div className="card space-y-3 p-4" role="alert">
          <p className="text-sm text-foreground">页面加载失败，请刷新后重试。</p>
          <button type="button" className="btn-secondary" onClick={() => window.location.reload()}>
            刷新页面
          </button>
        </div>
      )
    }
    return this.props.children
  }
}

export function LazyRouteOutlet() {
  const { pathname } = useLocation()
  return (
    <RouteBoundary pathname={pathname}>
      <Suspense fallback={<PageLoading />}>
        <Outlet />
      </Suspense>
    </RouteBoundary>
  )
}
