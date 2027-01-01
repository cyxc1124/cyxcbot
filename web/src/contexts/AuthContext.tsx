import {
  Activity,
  createContext,
  useLayoutEffect,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import {
  ADMIN_CHANGED,
  AUTH_VERSION_KEY,
  bindAdminSession,
  checkSession,
  clearLegacyToken,
  getMe,
  getSetupStatus,
  postLogin,
  postLogout,
  postSetup,
} from '../api/client'
import type { LoginRequest, SetupRequest, User } from '../api/types'
import { AuthShell } from '../components/AuthShell'
import { clearDashboardSamples } from '../utils/dashboardSamples'
import { reconcilePushActionOwner } from '../utils/pendingPushAction'
import { getInitErrorOnRefreshFailure } from './authRefresh'

interface AuthState {
  initialized: boolean | null
  initError: string | null
  user: User | null
  loading: boolean
  isAuthenticated: boolean
}

interface AuthContextValue extends AuthState {
  refresh: () => Promise<void>
  login: (data: LoginRequest) => Promise<void>
  setup: (data: SetupRequest) => Promise<void>
  logout: () => Promise<void>
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [initialized, setInitialized] = useState<boolean | null>(null)
  const [initError, setInitError] = useState<string | null>(null)
  const [user, setUser] = useState<User | null>(null)
  const [loading, setLoading] = useLoadingOnKeyChange('auth')
  const authOperation = useRef(0)
  const [paused, setPaused] = useState(false)
  const recheck = useRef<() => void>(() => {})

  useLayoutEffect(() => {
    if (!user) return
    let controller: AbortController | undefined
    let unbind: (() => void) | undefined
    const pause = () => {
      controller?.abort()
      unbind?.()
      clearDashboardSamples()
      setPaused(true)
    }
    const resume = () => {
      unbind = bindAdminSession(user.username, pause)
      setPaused(false)
    }
    const verify = async () => {
      pause()
      controller = new AbortController()
      const { signal } = controller
      const current = await checkSession(signal).catch(() => null)
      if (!signal.aborted && current?.id === user.id && current?.username === user.username && current.is_admin === user.is_admin) resume()
    }
    const changed = (event: StorageEvent) => {
      if (event.key === AUTH_VERSION_KEY) void verify()
    }
    recheck.current = verify
    resume()
    window.addEventListener('storage', changed)
    return () => {
      window.removeEventListener('storage', changed)
      controller?.abort()
      unbind?.()
    }
  }, [user])

  const refresh = useCallback(async () => {
    const operation = ++authOperation.current
    clearLegacyToken()
    setLoading(true)
    setInitError(null)
    let setupKnown = false

    try {
      const status = await getSetupStatus()
      if (operation !== authOperation.current) return
      setInitialized(status.initialized)
      setupKnown = true

      if (!status.initialized) {
        clearDashboardSamples()
        setUser(null)
        return
      }

      const me = await getMe()
      if (operation !== authOperation.current) return
      reconcilePushActionOwner(me)
      setUser(me)
    } catch (err) {
      if (operation !== authOperation.current) return
      clearDashboardSamples()
      setUser(null)
      const errorMessage = getInitErrorOnRefreshFailure(setupKnown, err)
      if (errorMessage) {
        setInitError(errorMessage)
      }
    } finally {
      if (operation === authOperation.current) setLoading(false)
    }
  }, [setLoading])

  useMountAsync(refresh)

  const login = useCallback(async (data: LoginRequest) => {
    const operation = ++authOperation.current
    clearDashboardSamples()
    await postLogin(data)
    const me = await getMe()
    if (operation !== authOperation.current) return
    reconcilePushActionOwner(me)
    clearDashboardSamples()
    setUser(me)
    setInitialized(true)
  }, [])

  const setup = useCallback(async (data: SetupRequest) => {
    const operation = ++authOperation.current
    clearDashboardSamples()
    await postSetup(data)
    const me = await getMe()
    if (operation !== authOperation.current) return
    clearDashboardSamples()
    setUser(me)
    setInitialized(true)
  }, [])

  const logout = useCallback(async () => {
    const operation = ++authOperation.current
    clearDashboardSamples()
    await postLogout()
    if (operation === authOperation.current) setUser(null)
  }, [])

  const value = useMemo<AuthContextValue>(
    () => ({
      initialized,
      initError,
      user,
      loading,
      isAuthenticated: !!user,
      refresh,
      login,
      setup,
      logout,
    }),
    [initialized, initError, user, loading, refresh, login, setup, logout],
  )

  return (
    <AuthContext.Provider value={value}>
      <Activity mode={paused ? 'hidden' : 'visible'}>{children}</Activity>
      {paused && (
        <AuthShell subtitle="登录状态已更新">
          <p role="alert" className="rounded-lg bg-[var(--status-warning-bg)] px-3 py-2 text-sm text-[var(--status-warning-fg)]">{ADMIN_CHANGED}。本页操作已暂停。</p>
          <p className="my-4 text-sm text-muted-foreground">请在其他标签页登录原账号，再返回此页核实。</p>
          <button className="btn-primary w-full" onClick={() => recheck.current()}>核实登录身份</button>
          <a className="btn-ghost mt-1 w-full" href="/login" target="_blank" rel="noopener noreferrer">打开登录页</a>
        </AuthShell>
      )}
    </AuthContext.Provider>
  )
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) {
    throw new Error('useAuth must be used within AuthProvider')
  }
  return ctx
}
