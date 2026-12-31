import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  getConnectionsStatus,
  getDynamicMonitorStatus,
  getLiveMonitorStatus,
  getMonitorStatus,
  getPushSummary,
  getSystemMonitorStatus,
  getXMonitorStatus,
} from '../api/client'
import type {
  ConnectionsStatus,
  DynamicMonitorStatus,
  LiveMonitorStatus,
  SystemMonitorStatus,
  XMonitorStatus,
} from '../api/types'
import { Icon } from '../components/Icon'
import { LoadErrorBanner } from '../components/LoadErrorBanner'
import { PageLoading } from '../components/LoadingSpinner'
import { PushBacklogModal } from '../components/PushBacklogModal'
import { useAuth } from '../contexts/AuthContext'
import { useLiveUptime } from '../hooks/useLiveUptime'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { formatApiError } from '../utils/apiError'
import {
  appendDashboardSample,
  buildDashboardSampleScope,
  computeCheckSlots,
  extractSparklineSegments,
  getDashboardSampleEpoch,
  pruneDashboardSamplesStorage,
  readDashboardSamples,
  type DashboardSample,
} from '../utils/dashboardSamples'
import { formatMemoryMb, formatUptime } from '../utils/format'
import { DashboardOverviewSection } from './DashboardOverviewSection'
import {
  DashboardResourcesPanel,
  DashboardStatusBoard,
  type BoardView,
} from './DashboardStatusBoard'
import {
  applyBacklogCount,
  createBacklogModalState,
  dismissBacklogModal,
  handleBacklogQueryError,
} from './push/pushHelpers'

type DetailTab = 'board' | 'resources'

function formatClock(date: Date | null): string | null {
  if (!date) return null
  return date.toLocaleTimeString('zh-CN', { hour12: false })
}

export function DashboardPage() {
  const canManagePush = useAuth().user?.is_admin === true
  const navigate = useNavigate()
  const [backlogModal, setBacklogModal] = useState(createBacklogModalState)

  useEffect(() => {
    if (!canManagePush) return
    let request: AbortController | undefined
    const refresh = async () => {
      // 上次查询若仍未完成，取消后再查，以免迟到的结果覆盖最新数量。
      request?.abort()
      request = new AbortController()
      const { signal } = request
      try {
        const { pending_count: count } = await getPushSummary(signal)
        if (signal.aborted || !Number.isSafeInteger(count) || count < 0) return
        setBacklogModal((prev) => applyBacklogCount(prev, count))
      } catch {
        if (!signal.aborted) setBacklogModal(handleBacklogQueryError)
      }
    }
    void refresh()
    const timer = setInterval(refresh, 30000)
    return () => {
      clearInterval(timer)
      request?.abort()
    }
  }, [canManagePush])

  const dismiss = () => setBacklogModal(dismissBacklogModal)

  return (
    <>
      <DashboardOverview />
      <PushBacklogModal
        open={canManagePush && backlogModal.open}
        count={backlogModal.pendingCount ?? 0}
        onDismiss={dismiss}
        onGoToQueue={() => {
          dismiss()
          navigate('/push/queue')
        }}
      />
    </>
  )
}

export function DashboardOverview() {
  const { user } = useAuth()
  const sampleScope = useMemo(() => buildDashboardSampleScope(user), [user])

  const [loading, setLoading] = useLoadingOnKeyChange('dashboard')
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState('')
  const [connectionError, setConnectionError] = useState('')
  const loadingConnectionsGenRef = useRef<number | null>(null)
  const activeGenerationRef = useRef(0)
  const [running, setRunning] = useState(false)
  const [uptime, setUptime] = useState(0)
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null)
  const [system, setSystem] = useState<SystemMonitorStatus | null>(null)
  const [connections, setConnections] = useState<ConnectionsStatus | null>(null)
  const [dynamicMonitor, setDynamicMonitor] = useState<DynamicMonitorStatus | null>(null)
  const [liveMonitor, setLiveMonitor] = useState<LiveMonitorStatus | null>(null)
  const [xMonitor, setXMonitor] = useState<XMonitorStatus | null>(null)
  const [sampleState, setSampleState] = useState<{ scope: string; items: DashboardSample[] }>(() => ({
    scope: sampleScope,
    items: readDashboardSamples(sampleScope),
  }))
  const [detailTab, setDetailTab] = useState<DetailTab>('board')
  const [boardView, setBoardView] = useState<BoardView>('columns')

  // readDashboardSamples 为纯只读函数，渲染期不会修改 sessionStorage
  const samples = useMemo(
    () => (sampleState.scope === sampleScope ? sampleState.items : readDashboardSamples(sampleScope)),
    [sampleScope, sampleState],
  )

  const load = useCallback(async (expectedGen?: number) => {
    const gen = expectedGen ?? activeGenerationRef.current
    const sessionEpoch = getDashboardSampleEpoch()
    try {
      const [status, sys, dynamic, live, x] = await Promise.all([
        getMonitorStatus(),
        getSystemMonitorStatus(),
        getDynamicMonitorStatus(),
        getLiveMonitorStatus(),
        getXMonitorStatus(),
      ])
      // 卸载、切换账号或登出后丢弃在途响应，避免写回旧会话
      if (gen !== activeGenerationRef.current || sessionEpoch !== getDashboardSampleEpoch()) {
        return
      }
      setRunning(status.running)
      setUptime(status.uptime_seconds)
      setSystem(sys)
      setDynamicMonitor(dynamic)
      setLiveMonitor(live)
      setXMonitor(x)
      setLastUpdated(new Date())
      if (sampleScope) {
        const nextItems = appendDashboardSample(
          sampleScope,
          {
            ts: Date.now(),
            dynamicChecks: dynamic.checks_total,
            liveChecks: live.checks_total,
            xChecks: x.checks_total,
            processCpuPercent: sys.process_cpu_percent,
            processMemoryMb: sys.process_memory_mb,
            diskPercent: sys.disk_percent,
          },
          undefined,
          sessionEpoch,
        )
        setSampleState({ scope: sampleScope, items: nextItems })
      }
      setError('')
    } catch (err) {
      if (gen !== activeGenerationRef.current || sessionEpoch !== getDashboardSampleEpoch()) {
        return
      }
      setError(formatApiError(err, '加载失败'))
    } finally {
      if (gen === activeGenerationRef.current) {
        setLoading(false)
      }
    }
  }, [sampleScope, setLoading])

  const loadConnections = useCallback(async (expectedGen?: number) => {
    const gen = expectedGen ?? activeGenerationRef.current
    if (gen !== activeGenerationRef.current) return
    if (loadingConnectionsGenRef.current === gen) return
    loadingConnectionsGenRef.current = gen
    try {
      const next = await getConnectionsStatus()
      if (gen !== activeGenerationRef.current) return
      setConnections(next)
      setConnectionError('')
    } catch (err) {
      if (gen !== activeGenerationRef.current) return
      setConnectionError(formatApiError(err, '加载账号与连接状态失败'))
    } finally {
      if (loadingConnectionsGenRef.current === gen) {
        loadingConnectionsGenRef.current = null
      }
    }
  }, [])

  const handleManualRefresh = async () => {
    if (refreshing) return
    const gen = activeGenerationRef.current
    setRefreshing(true)
    try {
      await Promise.all([load(gen), loadConnections(gen)])
    } finally {
      if (gen === activeGenerationRef.current) {
        setRefreshing(false)
      }
    }
  }

  const retryLoad = useCallback(() => {
    setLoading(true)
    void load(activeGenerationRef.current)
  }, [load, setLoading])

  useEffect(() => {
    const gen = ++activeGenerationRef.current
    pruneDashboardSamplesStorage(sampleScope)
    void load(gen)
    void loadConnections(gen)
    const timer = setInterval(() => {
      void load(gen)
      void loadConnections(gen)
    }, 30000)
    return () => {
      clearInterval(timer)
      activeGenerationRef.current += 1
    }
  }, [load, loadConnections, sampleScope])

  const liveUptime = useLiveUptime(uptime, running)

  const dynamicSlots = useMemo(() => computeCheckSlots(samples, 'dynamicChecks'), [samples])
  const liveSlots = useMemo(() => computeCheckSlots(samples, 'liveChecks'), [samples])
  const xSlots = useMemo(() => computeCheckSlots(samples, 'xChecks'), [samples])

  const cpuSeries = useMemo(() => extractSparklineSegments(samples, 'processCpuPercent'), [samples])
  const memSeries = useMemo(() => extractSparklineSegments(samples, 'processMemoryMb'), [samples])
  const diskSeries = useMemo(() => extractSparklineSegments(samples, 'diskPercent'), [samples])

  if (loading && !system && !error) return <PageLoading />

  const processCpuNormalized =
    system && system.cpu_count > 0
      ? Math.min(100, Math.max(0, system.process_cpu_percent / system.cpu_count))
      : null
  const memDenominator = system ? (system.memory_limit_mb || system.memory_total_mb) : 0
  const processMemPercent =
    system && memDenominator > 0
      ? Math.min(100, Math.max(0, (system.process_memory_mb / memDenominator) * 100))
      : null
  const memLimitLabel = system
    ? system.memory_limit_mb
      ? `限额 ${formatMemoryMb(system.memory_limit_mb)}`
      : `整机 ${formatMemoryMb(system.memory_total_mb)}`
    : '—'
  const updatedClock = formatClock(lastUpdated)

  return (
    <div className="space-y-4">
      {/* Header Row: keep refresh button right-aligned on title line even at 320px */}
      <div>
        <div className="flex items-center justify-between gap-2 sm:gap-3">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1">
            <h2 className="page-title shrink-0">运行概览</h2>
            <span
              className={`inline-flex shrink-0 items-center gap-1.5 text-xs font-medium ${
                running ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'
              }`}
            >
              <span
                aria-hidden="true"
                className={`size-1.5 rounded-full ${running ? 'bg-[var(--status-success-fg)]' : 'bg-icon-muted'}`}
              />
              {running ? '机器草运行中' : '机器草已停止'}
            </span>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            <span className="hidden text-xs text-muted-foreground sm:inline">每 30 秒自动刷新</span>
            <button
              type="button"
              onClick={() => void handleManualRefresh()}
              disabled={refreshing}
              aria-label="立即刷新"
              title="立即刷新"
              className="inline-flex size-8 items-center justify-center rounded-lg border border-input bg-background text-body shadow-[var(--control-shadow)] transition-colors duration-150 hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-50 sm:size-9"
            >
              <Icon name="refresh" className={`size-4 ${refreshing ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </div>

        <p className="page-subtitle tabular-nums">
          已连续运行 {formatUptime(liveUptime)}
          {updatedClock ? ` · 上次更新 ${updatedClock}` : ''}
        </p>
      </div>

      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}
      {connectionError && (
        <LoadErrorBanner
          message={connectionError}
          onRetry={() => void loadConnections(activeGenerationRef.current)}
        />
      )}

      <DashboardOverviewSection
        dynamicMonitor={dynamicMonitor}
        liveMonitor={liveMonitor}
        xMonitor={xMonitor}
        dynamicSlots={dynamicSlots}
        liveSlots={liveSlots}
        xSlots={xSlots}
      />

      {/* Running Details Strip */}
      <div className="flex flex-col gap-2.5 border-y border-border py-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:gap-3">
          <h3 className="text-[17px] leading-6 font-semibold tracking-[-0.01em] text-foreground">
            运行详情
          </h3>
          <span aria-hidden="true" className="hidden h-4 w-px bg-border sm:block" />
          <div className="flex w-full items-center gap-1 sm:w-auto">
            <div
              role="tablist"
              aria-label="运行详情视图"
              className="grid min-w-0 flex-[2] grid-cols-2 gap-1 sm:flex sm:flex-initial sm:items-center"
            >
              <button
                type="button"
                role="tab"
                aria-selected={detailTab === 'board'}
                onClick={() => setDetailTab('board')}
                className={`inline-flex min-h-8 w-full items-center justify-center gap-1.5 whitespace-nowrap rounded-[7px] px-2 py-1 text-xs transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:w-auto sm:justify-start sm:px-2.5 sm:text-[13px] ${
                  detailTab === 'board'
                    ? 'bg-muted font-semibold text-foreground'
                    : 'font-medium text-muted-foreground hover:bg-hover hover:text-foreground'
                }`}
              >
                <Icon name="grid" className="size-3.5 shrink-0" />
                <span>状态看板</span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={detailTab === 'resources'}
                onClick={() => setDetailTab('resources')}
                className={`inline-flex min-h-8 w-full items-center justify-center gap-1.5 whitespace-nowrap rounded-[7px] px-2 py-1 text-xs transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:w-auto sm:justify-start sm:px-2.5 sm:text-[13px] ${
                  detailTab === 'resources'
                    ? 'bg-muted font-semibold text-foreground'
                    : 'font-medium text-muted-foreground hover:bg-hover hover:text-foreground'
                }`}
              >
                <Icon name="chart" className="size-3.5 shrink-0" />
                <span>资源用量</span>
              </button>
            </div>
            <Link
              to="/logs"
              className="inline-flex min-h-8 min-w-0 flex-1 items-center justify-center gap-1.5 whitespace-nowrap rounded-[7px] px-2 py-1 text-xs font-medium text-muted-foreground transition-colors duration-150 hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:flex-initial sm:justify-start sm:px-2.5 sm:text-[13px]"
            >
              <Icon name="document" className="size-3.5 shrink-0" />
              <span>运行日志</span>
            </Link>
          </div>
        </div>

        {detailTab === 'board' && (
          <div
            role="group"
            aria-label="看板布局"
            className="hidden items-center gap-0.5 rounded-lg border border-input bg-surface-subtle p-0.5 md:inline-flex"
          >
            <button
              type="button"
              aria-label="三栏看板视图"
              title="三栏看板视图"
              aria-pressed={boardView === 'columns'}
              onClick={() => setBoardView('columns')}
              className={`inline-flex size-7 items-center justify-center rounded-[6px] transition-colors ${
                boardView === 'columns'
                  ? 'bg-background text-foreground shadow-[var(--control-shadow)]'
                  : 'text-icon-muted hover:text-foreground'
              }`}
            >
              <Icon name="columns" className="size-3.5" />
            </button>
            <button
              type="button"
              aria-label="分组列表视图"
              title="分组列表视图"
              aria-pressed={boardView === 'list'}
              onClick={() => setBoardView('list')}
              className={`inline-flex size-7 items-center justify-center rounded-[6px] transition-colors ${
                boardView === 'list'
                  ? 'bg-background text-foreground shadow-[var(--control-shadow)]'
                  : 'text-icon-muted hover:text-foreground'
              }`}
            >
              <Icon name="list" className="size-3.5" />
            </button>
          </div>
        )}
      </div>

      {detailTab === 'board' ? (
        <DashboardStatusBoard
          boardView={boardView}
          connections={connections}
          dynamicMonitor={dynamicMonitor}
          liveMonitor={liveMonitor}
          xMonitor={xMonitor}
          system={system}
          cpuSeries={cpuSeries}
          memSeries={memSeries}
          diskSeries={diskSeries}
          processCpuNormalized={processCpuNormalized}
          processMemPercent={processMemPercent}
          memLimitLabel={memLimitLabel}
          onOpenResources={() => setDetailTab('resources')}
        />
      ) : (
        <DashboardResourcesPanel
          system={system}
          processCpuNormalized={processCpuNormalized}
          processMemPercent={processMemPercent}
          memLimitLabel={memLimitLabel}
        />
      )}
    </div>
  )
}
