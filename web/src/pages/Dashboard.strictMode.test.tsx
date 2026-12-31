import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as apiClient from '../api/client'
import type {
  ConnectionsStatus,
  DynamicMonitorStatus,
  LiveMonitorStatus,
  MonitorStatus,
  SystemMonitorStatus,
  XMonitorStatus,
} from '../api/types'
import {
  buildDashboardSampleScope,
  clearDashboardSamples,
  readDashboardSamples,
} from '../utils/dashboardSamples'
import { DashboardOverview } from './Dashboard'

const effectCallbacks: (() => void | (() => void))[] = []
const stateSetters: ReturnType<typeof vi.fn>[] = []

vi.mock('react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react')>()
  return {
    ...actual,
    useEffect: (cb: () => void | (() => void)) => {
      effectCallbacks.push(cb)
    },
    useState: <T,>(initial: T | (() => T)) => {
      const value = typeof initial === 'function' ? (initial as () => T)() : initial
      const setter = vi.fn()
      stateSetters.push(setter)
      return [value, setter] as const
    },
  }
})

vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: { id: 1, username: 'admin', is_admin: true } }),
}))
vi.mock('../hooks/useLoadingOnKeyChange', () => ({
  useLoadingOnKeyChange: () => [false, vi.fn()],
}))
vi.mock('../hooks/useLiveUptime', () => ({
  useLiveUptime: (seconds: number) => seconds,
}))
vi.mock('../api/client', () => ({
  getMonitorStatus: vi.fn(),
  getSystemMonitorStatus: vi.fn(),
  getDynamicMonitorStatus: vi.fn(),
  getLiveMonitorStatus: vi.fn(),
  getXMonitorStatus: vi.fn(),
  getConnectionsStatus: vi.fn(),
}))

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve()
  }
}

const monitorStatus: MonitorStatus = { running: true, uptime_seconds: 120, last_check_at: null }
const systemStatus: SystemMonitorStatus = {
  process_cpu_percent: 4.5,
  process_memory_mb: 128,
  db_size_mb: 2,
  log_size_mb: 1,
  cpu_percent: 10,
  cpu_count: 4,
  memory_percent: 25,
  memory_used_mb: 2048,
  memory_total_mb: 8192,
  memory_limit_mb: null,
  disk_percent: 30,
}
const pollSchedule = {
  strategy: 'stagger',
  target_count: 1,
  configured_interval_seconds: 60,
  tick_interval_seconds: 60,
  per_target_cycle_seconds: 60,
  requests_per_second_avg: 0.02,
  requests_per_second_peak: 0.1,
  meets_configured_interval: true,
}
const dynamicStatus: DynamicMonitorStatus = {
  enabled: true, interval_seconds: 60, target_count: 1, poll_schedule: pollSchedule,
  last_check_at: null, last_fetch_at: null, last_error: null, checks_total: 10, new_dynamics_total: 1,
}
const liveStatus: LiveMonitorStatus = {
  enabled: true, interval_seconds: 60, use_websocket: false, target_count: 1, poll_schedule: pollSchedule,
  last_check_at: null, last_error: null, live_rooms: 0, checks_total: 5,
}
const xStatus: XMonitorStatus = {
  enabled: false, interval_seconds: 60, target_count: 0, poll_schedule: pollSchedule,
  last_check_at: null, last_error: null, checks_total: 0, new_tweets_total: 0,
}

function makeConnections(label: string): ConnectionsStatus {
  return {
    bilibili: { status: 'logged_in', configured: true, logged_in: true, username: label, uid: '12345' },
    qq: { connected: true, bot_count: 1, bots: [{ qq: '10001', nickname: label }], message: '已连接 1 个 QQ 账号' },
    official_qq: { connected: true, configured: true, app_id: label, is_sandbox: false, use_websocket: false, message: 'Webhook 已接入' },
  }
}

describe('DashboardOverview StrictMode generation-scoped connection lock', () => {
  let store: Map<string, string>

  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    effectCallbacks.length = 0
    stateSetters.length = 0

    store = new Map<string, string>()
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value) },
      removeItem: (key: string) => { store.delete(key) },
      clear: () => { store.clear() },
    })
    clearDashboardSamples()

    vi.mocked(apiClient.getMonitorStatus).mockResolvedValue(monitorStatus)
    vi.mocked(apiClient.getSystemMonitorStatus).mockResolvedValue(systemStatus)
    vi.mocked(apiClient.getDynamicMonitorStatus).mockResolvedValue(dynamicStatus)
    vi.mocked(apiClient.getLiveMonitorStatus).mockResolvedValue(liveStatus)
    vi.mocked(apiClient.getXMonitorStatus).mockResolvedValue(xStatus)
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('does not skip StrictMode second mount, keeps new gen lock when old gen finishes first, and discards post-unmount/logout responses', async () => {
    const conn1 = deferred<ConnectionsStatus>()
    const conn2 = deferred<ConnectionsStatus>()
    const conn3 = deferred<ConnectionsStatus>()
    vi.mocked(apiClient.getConnectionsStatus)
      .mockReturnValueOnce(conn1.promise)
      .mockReturnValueOnce(conn2.promise)
      .mockReturnValueOnce(conn3.promise)

    renderToStaticMarkup(<MemoryRouter><DashboardOverview /></MemoryRouter>)

    // DashboardOverview's own data-loading useEffect is registered first (before SessionDotMatrix child effects)
    const dashboardEffect = effectCallbacks[0]
    expect(dashboardEffect).toBeTypeOf('function')
    // setConnections is the 8th useState in DashboardOverview (index 7)
    const setConnections = stateSetters[7]
    expect(setConnections).toBeTypeOf('function')

    // Simulate React StrictMode dev sequence: mount1 -> cleanup1 -> mount2
    const cleanup1 = dashboardEffect()
    expect(apiClient.getConnectionsStatus).toHaveBeenCalledTimes(1)

    if (typeof cleanup1 === 'function') cleanup1()

    const cleanup2 = dashboardEffect()
    // Second mount MUST NOT be skipped by gen 1's still-in-flight lock
    expect(apiClient.getConnectionsStatus).toHaveBeenCalledTimes(2)

    // Old gen 1 resolves first while gen 2 is still in flight
    conn1.resolve(makeConnections('stale-gen-1'))
    await flushMicrotasks()
    expect(setConnections).not.toHaveBeenCalled()

    // While gen 2 is still in flight, 30s interval tick MUST still be deduplicated
    // (proving gen 1's finally did NOT release gen 2's lock)
    vi.advanceTimersByTime(30_000)
    expect(apiClient.getConnectionsStatus).toHaveBeenCalledTimes(2)

    // Gen 2 resolves -> updates connection cards out of "检查中"
    const freshPayload = makeConnections('fresh-gen-2')
    conn2.resolve(freshPayload)
    await flushMicrotasks()
    expect(setConnections).toHaveBeenCalledTimes(1)
    expect(setConnections).toHaveBeenCalledWith(freshPayload)

    // After gen 2 completes, its finally released the lock so next 30s tick fires cleanly
    const lateMonitor = deferred<MonitorStatus>()
    vi.mocked(apiClient.getMonitorStatus).mockReturnValueOnce(lateMonitor.promise)
    vi.advanceTimersByTime(30_000)
    expect(apiClient.getConnectionsStatus).toHaveBeenCalledTimes(3)

    // Unmount + logout while req 3 and monitor refresh are in flight
    clearDashboardSamples()
    if (typeof cleanup2 === 'function') cleanup2()

    conn3.resolve(makeConnections('after-unmount'))
    lateMonitor.resolve(monitorStatus)
    await flushMicrotasks()

    // Neither stale connections nor stale samples may be written back after unmount/logout
    expect(setConnections).toHaveBeenCalledTimes(1)
    const scope = buildDashboardSampleScope({ id: 1, username: 'admin' })
    expect(readDashboardSamples(scope, Date.now())).toEqual([])
    expect(store.size).toBe(0)
  })
})
