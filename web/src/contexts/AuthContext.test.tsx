import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import * as apiClient from '../api/client'
import {
  appendDashboardSample,
  buildDashboardSampleScope,
  clearDashboardSamples,
  readDashboardSamples,
} from '../utils/dashboardSamples'
import { AuthProvider, useAuth } from './AuthContext'

vi.mock('../api/client', () => ({
  clearLegacyToken: vi.fn(),
  getMe: vi.fn(),
  getSetupStatus: vi.fn(),
  postLogin: vi.fn(),
  postLogout: vi.fn(),
  postSetup: vi.fn(),
}))

function captureAuthActions() {
  let actions: ReturnType<typeof useAuth> | null = null
  function Probe() {
    actions = useAuth()
    return null
  }
  renderToStaticMarkup(
    <AuthProvider>
      <Probe />
    </AuthProvider>,
  )
  if (!actions) throw new Error('Failed to capture AuthContext actions')
  return actions as ReturnType<typeof useAuth>
}

describe('AuthContext dashboard sample isolation', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    const store = new Map<string, string>()
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value) },
      removeItem: (key: string) => { store.delete(key) },
      clear: () => { store.clear() },
    })
    clearDashboardSamples()
  })

  it('clears previous user dashboard samples on logout, login, and setup', async () => {
    const scopeA = buildDashboardSampleScope({ id: 1, username: 'alice' })
    const now = Date.now()
    const seedSample = () =>
      appendDashboardSample(
        scopeA,
        {
          ts: now,
          dynamicChecks: 10,
          liveChecks: 5,
          xChecks: 2,
          processCpuPercent: 3,
          processMemoryMb: 200,
          diskPercent: 30,
        },
        now,
      )

    const auth = captureAuthActions()

    seedSample()
    expect(readDashboardSamples(scopeA, now)).toHaveLength(1)
    vi.mocked(apiClient.postLogout).mockResolvedValueOnce(undefined as never)
    await auth.logout()
    expect(readDashboardSamples(scopeA, now)).toEqual([])

    seedSample()
    expect(readDashboardSamples(scopeA, now)).toHaveLength(1)
    vi.mocked(apiClient.postLogin).mockResolvedValueOnce(undefined)
    vi.mocked(apiClient.getMe).mockResolvedValueOnce({ id: 2, username: 'bob', is_admin: true })
    await auth.login({ username: 'bob', password: 'secret' })
    expect(readDashboardSamples(scopeA, now)).toEqual([])

    seedSample()
    expect(readDashboardSamples(scopeA, now)).toHaveLength(1)
    vi.mocked(apiClient.postSetup).mockResolvedValueOnce(undefined)
    vi.mocked(apiClient.getMe).mockResolvedValueOnce({ id: 3, username: 'root', is_admin: true })
    await auth.setup({ username: 'root', password: 'password123' })
    expect(readDashboardSamples(scopeA, now)).toEqual([])
  })
})
