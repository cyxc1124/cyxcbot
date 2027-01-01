import { useState } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type {
  ConnectionsStatus,
  DynamicMonitorStatus,
  LiveMonitorStatus,
  SystemMonitorStatus,
  XMonitorStatus,
} from '../api/types'
import { MAX_CONTIGUOUS_GAP_MS, type DashboardSample } from '../utils/dashboardSamples'
import { DashboardOverview } from './Dashboard'

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: vi.fn(),
}))
vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: { id: 1, username: 'admin', is_admin: true } }),
}))
vi.mock('../hooks/useLoadingOnKeyChange', () => ({
  useLoadingOnKeyChange: () => [false, vi.fn()],
}))
vi.mock('../hooks/useLiveUptime', () => ({ useLiveUptime: (seconds: number) => seconds }))

const system: SystemMonitorStatus = {
  process_cpu_percent: 180,
  process_memory_mb: 286.4,
  db_size_mb: 12.5,
  log_size_mb: 4.2,
  cpu_percent: 25.0,
  cpu_count: 4,
  memory_percent: 42.0,
  memory_used_mb: 4096,
  memory_total_mb: 8192,
  memory_limit_mb: 2048,
  disk_percent: 36.8,
}

const defaultConnections: ConnectionsStatus = {
  bilibili: { status: 'logged_in', configured: true, logged_in: true, username: '小草喵', uid: '12608342' },
  qq: { connected: true, bot_count: 1, bots: [{ qq: '10001', nickname: '机器草' }], message: '已连接 1 个 QQ 账号' },
  official_qq: { connected: true, configured: true, app_id: 'app-1', is_sandbox: false, use_websocket: false, message: 'Webhook 已接入' },
}

const pollSchedule = {
  strategy: 'stagger',
  target_count: 5,
  configured_interval_seconds: 60,
  tick_interval_seconds: 12,
  per_target_cycle_seconds: 60,
  requests_per_second_avg: 0.08,
  requests_per_second_peak: 0.3,
  meets_configured_interval: true,
}

const dynamicMonitor: DynamicMonitorStatus = {
  enabled: true, interval_seconds: 60, target_count: 32, poll_schedule: pollSchedule,
  last_check_at: '2026-12-29T04:21:22Z', last_fetch_at: null, last_error: null, checks_total: 128456, new_dynamics_total: 326,
}

const liveMonitor: LiveMonitorStatus = {
  enabled: true, interval_seconds: 60, use_websocket: true, target_count: 18, poll_schedule: pollSchedule,
  last_check_at: '2026-12-29T04:21:16Z', last_error: null, live_rooms: 4, checks_total: 86240,
}

const xMonitor: XMonitorStatus = {
  enabled: false, interval_seconds: 60, target_count: 12, poll_schedule: pollSchedule,
  last_check_at: null, last_error: null, checks_total: 0, new_tweets_total: 158,
}

function renderDashboard({
  samples = [] as DashboardSample[],
  detailTab = 'board' as 'board' | 'resources',
  connections = defaultConnections,
  error = '',
  connectionError = '',
} = {}) {
  const states: unknown[] = [
    false, // refreshing
    error,
    connectionError,
    true, // running
    3661, // uptime
    new Date('2026-12-29T12:21:28+08:00'), // lastUpdated
    system,
    connections,
    dynamicMonitor,
    liveMonitor,
    xMonitor,
    { scope: 'user:1:admin', items: samples },
    detailTab,
    'columns', // boardView
    null, // SessionDotMatrix 1 measuredCols
    null, // SessionDotMatrix 2 measuredCols
    null, // SessionDotMatrix 3 measuredCols
  ]
  let idx = 0
  vi.mocked(useState).mockImplementation(() => [states[idx++], vi.fn()])
  return renderToStaticMarkup(<MemoryRouter><DashboardOverview /></MemoryRouter>)
}

describe('Dashboard redesign', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders stable-height cards with 38px hero classes, low-contrast empty dot matrix slots, and mobile anti-truncation layout', () => {
    const html = renderDashboard()
    expect(html).toContain('运行概览')
    expect(html).toContain('128,456')
    expect(html).toContain('86,240')
    expect(html).toContain('326 条新动态')
    expect(html).toContain('4 间在播')
    expect(html).toContain('158 条新推文')
    // Title row keeps refresh button right-aligned on the same line even at 320px (no flex-wrap on outer row)
    expect(html).toMatch(/<div class="flex items-center justify-between gap-2 sm:gap-3">[\s\S]*?<h2 class="page-title shrink-0">运行概览<\/h2>[\s\S]*?aria-label="立即刷新"[\s\S]*?<\/div><p class="page-subtitle tabular-nums">/)
    // Hero number classes with deterministic CSS cascade (38/47px on >=1111px) and stable card height (~184px)
    expect(html).toContain('metric-hero-value')
    expect(html).toContain('metric-hero-value-compact')
    expect(html).toContain('sm:min-h-[184px]')
    // Always renders dot-matrix placeholder slot with low-contrast background dots to prevent layout shift on first refresh
    expect(html).toContain('role="img"')
    expect(html).toContain('opacity="0.34"')
    expect(html).toContain('尚未形成连续采样间隔')
    // Mobile compact subtitle hides redundant "累计检查 · " prefix below sm to avoid "新推..." truncation
    expect(html).toContain('class="hidden sm:inline">累计检查 · </span>')
    // Running Details heading stacks cleanly above single-row 3-view bar on mobile
    expect(html).toContain('grid min-w-0 flex-[2] grid-cols-2 gap-1 sm:flex')
    expect(html).toContain('状态看板')
    expect(html).toContain('资源用量')
    expect(html).toContain('运行日志')
    // Honest CPU normalization (180% / 4 cores = 45%) and no fake 30m trends
    expect(html).toContain('aria-valuenow="45"')
    expect(html).not.toContain('近 30 分钟')
  })

  it('distinguishes unreadable Bilibili credentials from a missing login', () => {
    const html = renderDashboard({
      connections: {
        ...defaultConnections,
        bilibili: { status: 'unreadable', configured: false, logged_in: false, username: null, uid: null },
      },
    })
    expect(html).toContain('已保存，无法读取')
    expect(html).toContain('请核对原 WEB_SECRET_KEY')
    expect(html).not.toContain('前往 B 站账号登录')
    expect(html).not.toContain('重新登录')
  })

  it('keeps an inconclusive Bilibili check distinct from an expired session', () => {
    const html = renderDashboard({
      connections: {
        ...defaultConnections,
        bilibili: { status: 'verify_failed', configured: true, logged_in: false, username: null, uid: null },
      },
    })
    expect(html).toContain('登录状态未知')
    expect(html).toContain('请稍后重试')
    expect(html).not.toContain('重新登录')
    expect(html).not.toContain('未登录')
  })

  it('deduplicates Official Bot and QQ connection status cards across real backend payloads', () => {
    const html1 = renderDashboard({
      connections: {
        ...defaultConnections,
        official_qq: {
          connected: true,
          configured: true,
          app_id: '102345678',
          is_sandbox: false,
          use_websocket: false,
          message: '官方 Bot 已连接 AppID 102345678',
        },
      },
    })
    expect(html1).toContain('AppID 102345678')
    expect(html1).toContain('Webhook 模式已接入')
    expect(html1).not.toContain('已连接 已连接')
    expect(html1).not.toContain('Webhook · Webhook')

    const html2 = renderDashboard({
      connections: {
        ...defaultConnections,
        qq: { connected: false, bot_count: 0, bots: [], message: '未连接到 OneBot' },
        official_qq: {
          connected: true,
          configured: true,
          app_id: '102345678',
          is_sandbox: false,
          use_websocket: false,
          message: 'Webhook',
        },
      },
    })
    expect(html2).toContain('OneBot V11')
    expect(html2).not.toContain('Webhook · Webhook')

    const html3 = renderDashboard({
      connections: {
        ...defaultConnections,
        official_qq: {
          connected: false,
          configured: true,
          app_id: '102345678',
          is_sandbox: false,
          use_websocket: false,
          message: '已配置官方 Bot，等待首次有效 Webhook 事件',
        },
      },
    })
    expect(html3).toContain('等待连接')
    expect(html3).toContain('已配置官方 Bot，等待首次有效 Webhook 事件')
    expect(html3).not.toContain('Webhook · 已配置')
  })

  it('renders contiguous dot matrix deltas and sparklines when >= 2 valid samples exist', () => {
    const samples: DashboardSample[] = [
      { ts: 1000, dynamicChecks: 100, liveChecks: 50, xChecks: 0, processCpuPercent: 10, processMemoryMb: 200, diskPercent: 36 },
      { ts: 31_000, dynamicChecks: 108, liveChecks: 55, xChecks: 0, processCpuPercent: 12, processMemoryMb: 210, diskPercent: 36.8 },
    ]
    const html = renderDashboard({ samples })
    expect(html).toContain('采样 1 次')
    expect(html).toContain('+8')
    expect(html).toContain('采样 · 2 点')
    expect(html).toContain('<polyline')
    expect(html).not.toContain('近 30 分钟')
  })

  it('never renders counter resets or overlong gaps as 0 or continuous sparkline segments', () => {
    const t0 = 100_000
    // Counter reset + overlong gap with no contiguous >=2 resource pair
    const resetAndGap: DashboardSample[] = [
      { ts: t0, dynamicChecks: 200, liveChecks: 50, xChecks: 10, processCpuPercent: 10, processMemoryMb: 200, diskPercent: 36 },
      { ts: t0 + 30_000, dynamicChecks: 5, liveChecks: 55, xChecks: 10, processCpuPercent: 14, processMemoryMb: 205, diskPercent: 36 },
      { ts: t0 + 30_000 + MAX_CONTIGUOUS_GAP_MS + 5000, dynamicChecks: 12, liveChecks: 70, xChecks: 10, processCpuPercent: 16, processMemoryMb: 215, diskPercent: 36 },
      { ts: t0 + 60_000 + MAX_CONTIGUOUS_GAP_MS + 5000, dynamicChecks: 16, liveChecks: 75, xChecks: 10, processCpuPercent: 18, processMemoryMb: 220, diskPercent: 36 },
    ]
    const html = renderDashboard({ samples: resetAndGap })
    // Accessible summary reports both reset and gap without disguising them as 0
    expect(html).toContain('1 次计数重置')
    expect(html).toContain('1 次超长间隔')
    expect(html).toContain('未计作 0')
    // Hollow ring marker rendered for abnormal slot
    expect(html).toContain('stroke="var(--icon-muted)"')
    // Sparkline splits into 2 separate polylines per metric (3 metrics * 2 segments = 6 polylines)
    expect(html.match(/<polyline\b/g)?.length).toBe(6)
    expect(html).toContain('（含断点）')
  })

  it('preserves independent API and connection error banners and full resource breakdown tab', () => {
    const html = renderDashboard({
      detailTab: 'resources',
      error: '监控接口超时',
      connectionError: '连接接口异常',
    })
    expect(html).toContain('监控接口超时')
    expect(html).toContain('连接接口异常')
    expect(html).toContain('进程资源')
    expect(html).toContain('系统资源')
    expect(html).toContain('数据库占用')
    expect(html).toContain('日志占用')
  })
})
