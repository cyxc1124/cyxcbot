import { Link } from 'react-router-dom'
import type {
  BilibiliConnectionStatus,
  ConnectionsStatus,
  DynamicMonitorStatus,
  LiveMonitorStatus,
  OfficialQqConnectionStatus,
  QqConnectionStatus,
  SystemMonitorStatus,
  XMonitorStatus,
} from '../api/types'
import { Icon } from '../components/Icon'
import { ResourceUsageCard } from '../components/ResourceUsageCard'
import { splitValueUnit, type SparklineSeries } from '../utils/dashboardSamples'
import {
  formatDateTime,
  formatMemoryMb,
  formatMemoryUsage,
  formatStorageSize,
} from '../utils/format'

export type BoardView = 'columns' | 'list'
type BadgeTone = 'success' | 'warning' | 'danger' | 'neutral'

function formatCount(value: number | undefined | null): string {
  if (value == null) return '—'
  return value.toLocaleString('zh-CN')
}

function formatShortTimestamp(iso: string | null | undefined): string {
  if (!iso) return '暂无记录'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return formatDateTime(iso)
  const now = new Date()
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  return sameDay
    ? date.toLocaleTimeString('zh-CN', { hour12: false })
    : formatDateTime(iso)
}

function badgeClass(tone: BadgeTone): string {
  switch (tone) {
    case 'success':
      return 'badge-success'
    case 'warning':
      return 'badge-warning'
    case 'danger':
      return 'badge-danger'
    default:
      return 'badge-neutral'
  }
}

function bilibiliStatusInfo(b: BilibiliConnectionStatus | undefined): {
  badge: string
  tone: BadgeTone
  value: string
  detail: string
  actionLabel?: string
} {
  if (!b) return { badge: '检查中', tone: 'neutral', value: '—', detail: '等待获取 B 站登录状态' }
  if (b.status === 'logged_in' || b.logged_in) {
    return {
      badge: '已登录',
      tone: 'success',
      value: b.username || '已登录',
      detail: b.uid ? `UID ${b.uid}` : '已配置账号',
    }
  }
  switch (b.status) {
    case 'not_configured':
      return { badge: '未配置', tone: 'neutral', value: '未登录', detail: '前往 B 站账号登录', actionLabel: '登录' }
    case 'unreadable':
      return { badge: '凭据不可用', tone: 'warning', value: '已保存，无法读取', detail: '请核对原 WEB_SECRET_KEY' }
    case 'session_expired':
      return { badge: '已失效', tone: 'warning', value: '未登录', detail: '登录已失效 · 重新登录', actionLabel: '重新登录' }
    case 'verify_failed':
      return { badge: '验证失败', tone: 'danger', value: '未登录', detail: '无法验证登录状态 · 重新登录', actionLabel: '重新登录' }
    default:
      return { badge: '状态未知', tone: 'neutral', value: '—', detail: '前往 B 站账号验证' }
  }
}

function qqStatusInfo(q: QqConnectionStatus | undefined): {
  badge: string
  tone: BadgeTone
  value: string
  detail: string
} {
  if (!q) return { badge: '检查中', tone: 'neutral', value: '—', detail: '等待获取 OneBot 状态' }
  if (!q.connected) {
    return {
      badge: '未连接',
      tone: 'warning',
      value: 'OneBot V11',
      detail: q.message || '等待协议端接入',
    }
  }
  const primary = q.bot_count === 1 && q.bots[0]
    ? (q.bots[0].nickname || q.bots[0].qq)
    : `${q.bot_count} 个账号`
  return {
    badge: '已连接',
    tone: 'success',
    value: primary,
    detail: q.message || 'OneBot V11',
  }
}

function formatOfficialDetail(
  mode: string,
  message: string | undefined,
  appId: string | undefined,
  connected: boolean,
): string {
  const trimmed = (message ?? '').trim()
  if (!trimmed) {
    return connected ? `${mode} 模式已接入` : `${mode} 模式`
  }
  const lowerMsg = trimmed.toLowerCase()
  const lowerMode = mode.toLowerCase()
  if (lowerMsg === lowerMode) {
    return connected ? `${mode} 模式已接入` : `${mode} 模式`
  }
  if (lowerMsg.includes(lowerMode)) {
    return trimmed
  }
  if (appId && trimmed.includes(appId)) {
    return connected ? `${mode} 模式已接入` : `${mode} 模式`
  }
  return `${mode} · ${trimmed}`
}

function officialQqStatusInfo(q: OfficialQqConnectionStatus | undefined): {
  badge: string
  tone: BadgeTone
  value: string
  detail: string
} {
  if (!q) return { badge: '检查中', tone: 'neutral', value: '—', detail: '等待获取官方 Bot 状态' }
  const mode = q.use_websocket ? 'WebSocket' : 'Webhook'
  const appId = q.app_id?.trim()
  if (q.secret_unreadable) {
    return { badge: '凭据不可用', tone: 'warning', value: '无法解密', detail: q.message }
  }
  if (q.connected) {
    const value = appId ? `AppID ${appId}` : `${mode} 模式`
    const detail = appId
      ? formatOfficialDetail(mode, q.message, appId, true)
      : (() => {
          const trimmed = (q.message ?? '').trim()
          if (!trimmed || trimmed.toLowerCase() === mode.toLowerCase()) {
            return '官方 QQ 机器人已接入'
          }
          return trimmed
        })()
    return { badge: '已连接', tone: 'success', value, detail }
  }
  if (q.configured) {
    const value = appId ? `AppID ${appId}` : `${mode} 模式`
    return {
      badge: '等待连接',
      tone: 'warning',
      value,
      detail: formatOfficialDetail(mode, q.message, undefined, false),
    }
  }
  return { badge: '未配置', tone: 'neutral', value: '未接入', detail: '前往机器人接入配置' }
}

/** 基于真实会话采样的分段迷你折线；仅绘制连续段（>=2 点），遇缺测或超长间隔自动断开，无连续段时返回 null。 */
function SessionSparkline({
  series,
  colorVar,
  label,
}: {
  series: SparklineSeries
  colorVar: string
  label: string
}) {
  if (series.segments.length === 0 || series.min === null || series.max === null) return null
  const width = 92
  const height = 28
  const pad = 2
  const denom = Math.max(series.totalSlots - 1, 1)
  const span = series.max - series.min || 1

  const toCoords = (slotIndex: number, val: number) => {
    const x = pad + (slotIndex / denom) * (width - pad * 2)
    const y = height - pad - ((val - series.min!) / span) * (height - pad * 2)
    return { x, y }
  }

  const ariaSummary = series.hasBreaks
    ? `${label}会话内真实采样：共 ${series.validCount} 个有效点，${series.segments.length} 段连续曲线（缺测或超长间隔处已断开）`
    : `${label}会话内真实采样：共 ${series.validCount} 个连续采样点`

  return (
    <div className="flex flex-col items-end gap-0.5">
      <svg
        width={width}
        height={height}
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label={ariaSummary}
        className="shrink-0 overflow-visible"
      >
        {series.segments.map((segment, segIndex) => {
          const points = segment
            .map((pt) => {
              const { x, y } = toCoords(pt.slotIndex, pt.value)
              return `${x.toFixed(1)},${y.toFixed(1)}`
            })
            .join(' ')
          return (
            <polyline
              key={segIndex}
              fill="none"
              stroke={`var(${colorVar})`}
              strokeWidth="1.6"
              strokeLinecap="round"
              strokeLinejoin="round"
              points={points}
            />
          )
        })}
        {series.isolatedPoints.map((pt) => {
          const { x, y } = toCoords(pt.slotIndex, pt.value)
          return (
            <circle
              key={pt.ts}
              cx={x}
              cy={y}
              r="1.5"
              fill={`var(${colorVar})`}
            />
          )
        })}
      </svg>
      <span
        className="text-[10px] leading-3 text-muted-foreground tabular-nums"
        title={ariaSummary}
      >
        采样 · {series.validCount} 点{series.hasBreaks ? '（含断点）' : ''}
      </span>
    </div>
  )
}

interface DashboardStatusBoardProps {
  boardView: BoardView
  connections: ConnectionsStatus | null
  dynamicMonitor: DynamicMonitorStatus | null
  liveMonitor: LiveMonitorStatus | null
  xMonitor: XMonitorStatus | null
  system: SystemMonitorStatus | null
  cpuSeries: SparklineSeries
  memSeries: SparklineSeries
  diskSeries: SparklineSeries
  processCpuNormalized: number | null
  processMemPercent: number | null
  memLimitLabel: string
  onOpenResources: () => void
}

export function DashboardStatusBoard({
  boardView,
  connections,
  dynamicMonitor,
  liveMonitor,
  xMonitor,
  system,
  cpuSeries,
  memSeries,
  diskSeries,
  processCpuNormalized,
  processMemPercent,
  memLimitLabel,
  onOpenResources,
}: DashboardStatusBoardProps) {
  const bilibiliInfo = bilibiliStatusInfo(connections?.bilibili)
  const qqInfo = qqStatusInfo(connections?.qq)
  const officialInfo = officialQqStatusInfo(connections?.official_qq)
  const processMemParts = system
    ? splitValueUnit(formatMemoryMb(system.process_memory_mb))
    : { value: '—', unit: '' }

  return (
    <div
      className={
        boardView === 'columns'
          ? 'grid grid-cols-1 gap-[var(--dashboard-gap)] md:grid-cols-3'
          : 'space-y-3'
      }
    >
      {/* Column 1: 账号与连接 */}
      <section className="kanban-column" aria-label="账号与连接">
        <div className="flex items-center justify-between gap-2 px-2 pb-2">
          <div className="flex items-center gap-1.5">
            <Icon name="bolt" className="size-3.5 text-icon-muted" />
            <h4 className="text-[13.5px] leading-5 font-semibold text-foreground">账号与连接</h4>
            <span className="count-chip">3</span>
          </div>
          <Link to="/system/connections" className="text-xs text-muted-foreground transition-colors hover:text-foreground">
            接入设置
          </Link>
        </div>

        <div className={boardView === 'list' ? 'grid gap-[7px] md:grid-cols-3' : 'space-y-[7px]'}>
          <Link
            to="/bilibili/account"
            className="record-card group block hover:border-input focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="tv" className="size-3.5 text-[#E5588A]" />
                B 站账号
              </span>
              <span className={badgeClass(bilibiliInfo.tone)}>{bilibiliInfo.badge}</span>
            </div>
            <div className="mt-2.5 flex items-baseline justify-between gap-2 sm:block">
              <p className="truncate text-[18px] leading-[26px] font-semibold tracking-[-0.015em] text-foreground">
                {bilibiliInfo.value}
              </p>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:mt-3 sm:border-t sm:border-border/70 sm:pt-2">
                <span className="truncate tabular-nums">{bilibiliInfo.detail}</span>
                <Icon name="chevron-right" className="size-3.5 shrink-0 text-icon-muted transition-transform group-hover:translate-x-0.5" />
              </div>
            </div>
          </Link>

          <Link
            to="/system/connections"
            className="record-card group block hover:border-input focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="user" className="size-3.5 text-[var(--chart-blue)]" />
                QQ 登录
              </span>
              <span className={badgeClass(qqInfo.tone)}>{qqInfo.badge}</span>
            </div>
            <div className="mt-2.5 flex items-baseline justify-between gap-2 sm:block">
              <p className="truncate text-[18px] leading-[26px] font-semibold tracking-[-0.015em] text-foreground">
                {qqInfo.value}
              </p>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:mt-3 sm:border-t sm:border-border/70 sm:pt-2">
                <span className="truncate">{qqInfo.detail}</span>
                <Icon name="chevron-right" className="size-3.5 shrink-0 text-icon-muted transition-transform group-hover:translate-x-0.5" />
              </div>
            </div>
          </Link>

          <Link
            to="/system/connections"
            className="record-card group block hover:border-input focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="shield" className="size-3.5 text-[var(--chart-purple)]" />
                官方 Bot
              </span>
              <span className={badgeClass(officialInfo.tone)}>{officialInfo.badge}</span>
            </div>
            <div className="mt-2.5 flex items-baseline justify-between gap-2 sm:block">
              <p className="truncate text-[18px] leading-[26px] font-semibold tracking-[-0.015em] text-foreground">
                {officialInfo.value}
              </p>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:mt-3 sm:border-t sm:border-border/70 sm:pt-2">
                <span className="truncate">{officialInfo.detail}</span>
                <Icon name="chevron-right" className="size-3.5 shrink-0 text-icon-muted transition-transform group-hover:translate-x-0.5" />
              </div>
            </div>
          </Link>
        </div>
      </section>

      {/* Column 2: 监控任务 */}
      <section className="kanban-column" aria-label="监控任务">
        <div className="flex items-center justify-between gap-2 px-2 pb-2">
          <div className="flex items-center gap-1.5">
            <Icon name="clock" className="size-3.5 text-icon-muted" />
            <h4 className="text-[13.5px] leading-5 font-semibold text-foreground">监控任务</h4>
            <span className="count-chip">3</span>
          </div>
          <Link to="/bilibili/settings" className="text-xs text-muted-foreground transition-colors hover:text-foreground">
            订阅参数
          </Link>
        </div>

        <div className={boardView === 'list' ? 'grid gap-[7px] md:grid-cols-3' : 'space-y-[7px]'}>
          <Link
            to="/bilibili/dynamic"
            className="record-card group block hover:border-input focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="rss" className="size-3.5 text-icon-muted" />
                动态监控
              </span>
              <Icon name="arrow-up-right" className="size-3.5 text-icon-muted transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5" />
            </div>
            <div className="mt-2.5 flex items-baseline justify-between gap-2 sm:block">
              <p className="flex items-baseline gap-1.5">
                <span className="text-[23px] leading-[30px] font-semibold tracking-[-0.025em] tabular-nums text-foreground">
                  {formatCount(dynamicMonitor?.target_count)}
                </span>
                <span className="text-[13px] text-muted-foreground">位 UP 主</span>
              </p>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:mt-3 sm:border-t sm:border-border/70 sm:pt-2">
                <span className="inline-flex items-center gap-1">
                  <Icon name="clock" className="hidden size-3 sm:inline" />
                  最近检查
                </span>
                <span className="tabular-nums">{formatShortTimestamp(dynamicMonitor?.last_check_at)}</span>
              </div>
            </div>
            {dynamicMonitor?.last_error && (
              <p className="mt-2 truncate rounded-[5px] bg-[var(--status-danger-bg)] px-2 py-1 text-[11px] text-[var(--status-danger-fg)]" title={dynamicMonitor.last_error}>
                异常：{dynamicMonitor.last_error}
              </p>
            )}
          </Link>

          <Link
            to="/bilibili/live"
            className="record-card group block hover:border-input focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="signal" className="size-3.5 text-icon-muted" />
                直播监控
              </span>
              <Icon name="arrow-up-right" className="size-3.5 text-icon-muted transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5" />
            </div>
            <div className="mt-2.5 flex items-baseline justify-between gap-2 sm:block">
              <p className="flex items-baseline gap-1.5">
                <span className="text-[23px] leading-[30px] font-semibold tracking-[-0.025em] tabular-nums text-foreground">
                  {formatCount(liveMonitor?.target_count)}
                </span>
                <span className="text-[13px] text-muted-foreground">个直播间</span>
              </p>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:mt-3 sm:border-t sm:border-border/70 sm:pt-2">
                <span className="inline-flex items-center gap-1">
                  <Icon name="clock" className="hidden size-3 sm:inline" />
                  {liveMonitor?.use_websocket ? 'WebSocket · 最近检查' : '最近检查'}
                </span>
                <span className="tabular-nums">{formatShortTimestamp(liveMonitor?.last_check_at)}</span>
              </div>
            </div>
            {liveMonitor?.last_error && (
              <p className="mt-2 truncate rounded-[5px] bg-[var(--status-danger-bg)] px-2 py-1 text-[11px] text-[var(--status-danger-fg)]" title={liveMonitor.last_error}>
                异常：{liveMonitor.last_error}
              </p>
            )}
          </Link>

          <Link
            to="/x/subscriptions"
            className="record-card group block hover:border-input focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="x" className="size-3.5 text-icon-muted" />
                推文监控
              </span>
              <Icon name="arrow-up-right" className="size-3.5 text-icon-muted transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5" />
            </div>
            <div className="mt-2.5 flex items-baseline justify-between gap-2 sm:block">
              <p className="flex items-baseline gap-1.5">
                <span className="text-[23px] leading-[30px] font-semibold tracking-[-0.025em] tabular-nums text-foreground">
                  {formatCount(xMonitor?.target_count)}
                </span>
                <span className="text-[13px] text-muted-foreground">位博主</span>
              </p>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:mt-3 sm:border-t sm:border-border/70 sm:pt-2">
                <span className="inline-flex items-center gap-1">
                  <Icon name="clock" className="hidden size-3 sm:inline" />
                  最近检查
                </span>
                <span className="tabular-nums">{formatShortTimestamp(xMonitor?.last_check_at)}</span>
              </div>
            </div>
            {xMonitor?.last_error && (
              <p className="mt-2 truncate rounded-[5px] bg-[var(--status-danger-bg)] px-2 py-1 text-[11px] text-[var(--status-danger-fg)]" title={xMonitor.last_error}>
                异常：{xMonitor.last_error}
              </p>
            )}
          </Link>
        </div>
      </section>

      {/* Column 3: 资源概况 */}
      <section className="kanban-column" aria-label="资源概况">
        <div className="flex items-center justify-between gap-2 px-2 pb-2">
          <div className="flex items-center gap-1.5">
            <Icon name="server" className="size-3.5 text-icon-muted" />
            <h4 className="text-[13.5px] leading-5 font-semibold text-foreground">资源概况</h4>
            <span className="count-chip">3</span>
          </div>
          <button
            type="button"
            onClick={onOpenResources}
            className="text-xs text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
          >
            全部指标
          </button>
        </div>

        <div className={boardView === 'list' ? 'grid gap-[7px] md:grid-cols-3' : 'space-y-[7px]'}>
          <div className="record-card">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="cpu" className="size-3.5 text-icon-muted" />
                进程 CPU
              </span>
              <span className="text-[11px] text-muted-foreground">
                {system?.cpu_percent != null ? `整机 ${system.cpu_percent.toFixed(1)}%` : '—'}
              </span>
            </div>
            <div className="mt-2.5 flex items-end justify-between gap-3">
              <p className="flex items-baseline gap-1">
                <span className="text-[23px] leading-[30px] font-semibold tracking-[-0.025em] tabular-nums text-foreground">
                  {system ? system.process_cpu_percent.toFixed(1) : '—'}
                </span>
                {system && <span className="text-[13px] text-muted-foreground">%</span>}
              </p>
              {cpuSeries.segments.length > 0 ? (
                <SessionSparkline series={cpuSeries} colorVar="--chart-blue" label="进程 CPU" />
              ) : processCpuNormalized !== null ? (
                <div
                  className="mb-1.5 h-1.5 w-24 overflow-hidden rounded-full bg-muted"
                  role="progressbar"
                  aria-label="进程 CPU 按核占比"
                  aria-valuenow={Number(processCpuNormalized.toFixed(1))}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <div
                    className="h-full rounded-full bg-[var(--chart-blue)]"
                    style={{ width: `${processCpuNormalized}%` }}
                  />
                </div>
              ) : null}
            </div>
            <div className="mt-3 flex items-center justify-between gap-2 border-t border-border/70 pt-2 text-xs text-muted-foreground tabular-nums">
              <span>{system ? `${system.cpu_count} 核处理器` : '—'}</span>
              <span>进程资源</span>
            </div>
          </div>

          <div className="record-card">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="server" className="size-3.5 text-icon-muted" />
                进程内存
              </span>
              <span className="text-[11px] text-muted-foreground">
                {system?.memory_percent != null ? `整机 ${system.memory_percent.toFixed(1)}%` : '—'}
              </span>
            </div>
            <div className="mt-2.5 flex items-end justify-between gap-3">
              <p className="flex items-baseline gap-1">
                <span className="text-[23px] leading-[30px] font-semibold tracking-[-0.025em] tabular-nums text-foreground">
                  {processMemParts.value}
                </span>
                {processMemParts.unit && (
                  <span className="text-[13px] text-muted-foreground">{processMemParts.unit}</span>
                )}
              </p>
              {memSeries.segments.length > 0 ? (
                <SessionSparkline series={memSeries} colorVar="--chart-purple" label="进程内存" />
              ) : processMemPercent !== null ? (
                <div
                  className="mb-1.5 h-1.5 w-24 overflow-hidden rounded-full bg-muted"
                  role="progressbar"
                  aria-label="进程内存占比"
                  aria-valuenow={Number(processMemPercent.toFixed(1))}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <div
                    className="h-full rounded-full bg-[var(--chart-purple)]"
                    style={{ width: `${processMemPercent}%` }}
                  />
                </div>
              ) : null}
            </div>
            <div className="mt-3 flex items-center justify-between gap-2 border-t border-border/70 pt-2 text-xs text-muted-foreground tabular-nums">
              <span>常驻集 RSS</span>
              <span>{memLimitLabel}</span>
            </div>
          </div>

          <div className="record-card">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <Icon name="database" className="size-3.5 text-icon-muted" />
                磁盘空间
              </span>
              <span className="text-[11px] text-muted-foreground">
                {system ? `库 ${formatStorageSize(system.db_size_mb)}` : '—'}
              </span>
            </div>
            <div className="mt-2.5 flex items-end justify-between gap-3">
              <p className="flex items-baseline gap-1">
                <span className="text-[23px] leading-[30px] font-semibold tracking-[-0.025em] tabular-nums text-foreground">
                  {system ? system.disk_percent.toFixed(1) : '—'}
                </span>
                {system && <span className="text-[13px] text-muted-foreground">%</span>}
              </p>
              {diskSeries.segments.length > 0 ? (
                <SessionSparkline series={diskSeries} colorVar="--chart-green" label="磁盘空间" />
              ) : system ? (
                <div
                  className="mb-1.5 h-1.5 w-24 overflow-hidden rounded-full bg-muted"
                  role="progressbar"
                  aria-label="根分区磁盘占用"
                  aria-valuenow={Number(system.disk_percent.toFixed(1))}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <div
                    className="h-full rounded-full bg-[var(--chart-green)]"
                    style={{ width: `${Math.min(100, Math.max(0, system.disk_percent))}%` }}
                  />
                </div>
              ) : null}
            </div>
            <div className="mt-3 flex items-center justify-between gap-2 border-t border-border/70 pt-2 text-xs text-muted-foreground tabular-nums">
              <span>根分区占用</span>
              <span>{system ? `日志 ${formatStorageSize(system.log_size_mb)}` : '—'}</span>
            </div>
          </div>
        </div>
      </section>
    </div>
  )
}

interface DashboardResourcesPanelProps {
  system: SystemMonitorStatus | null
  processCpuNormalized: number | null
  processMemPercent: number | null
  memLimitLabel: string
}

export function DashboardResourcesPanel({
  system,
  processCpuNormalized,
  processMemPercent,
  memLimitLabel,
}: DashboardResourcesPanelProps) {
  return (
    <div className="space-y-6 pt-1">
      <section className="space-y-3">
        <div>
          <h4 className="section-title">进程资源</h4>
          <p className="mt-0.5 text-xs text-muted-foreground">
            本进程实际消耗 · CPU 显示原始值，进度条按核心数归一
          </p>
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <ResourceUsageCard
            label="进程 CPU"
            percent={processCpuNormalized}
            displayValue={system ? `${system.process_cpu_percent.toFixed(1)}%` : undefined}
            detail={system ? `${system.cpu_count} 核处理器` : undefined}
          />
          <ResourceUsageCard
            label="进程内存 (RSS)"
            percent={processMemPercent}
            displayValue={system ? formatMemoryMb(system.process_memory_mb) : undefined}
            detail={system ? `常驻集 · ${memLimitLabel}` : undefined}
          />
          <ResourceUsageCard
            label="数据库占用"
            percent={null}
            displayValue={system ? formatStorageSize(system.db_size_mb) : undefined}
            detail="SQLite / 数据文件"
          />
          <ResourceUsageCard
            label="日志占用"
            percent={null}
            displayValue={system ? formatStorageSize(system.log_size_mb) : undefined}
            detail="本地滚动日志文件"
          />
        </div>
      </section>

      <section className="space-y-3">
        <div>
          <h4 className="section-title">系统资源</h4>
          <p className="mt-0.5 text-xs text-muted-foreground">整机参考指标</p>
        </div>
        <div className="grid gap-3 sm:grid-cols-3">
          <ResourceUsageCard
            label="系统 CPU"
            percent={system?.cpu_percent}
            detail="整机处理器占用"
          />
          <ResourceUsageCard
            label="系统内存"
            percent={system?.memory_percent}
            detail={
              system
                ? formatMemoryUsage(system.memory_used_mb, system.memory_total_mb)
                : undefined
            }
          />
          <ResourceUsageCard
            label="磁盘空间"
            percent={system?.disk_percent}
            detail="根分区占用"
          />
        </div>
      </section>
    </div>
  )
}
