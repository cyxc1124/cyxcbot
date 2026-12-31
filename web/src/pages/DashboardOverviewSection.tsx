import { useEffect, useRef, useState } from 'react'
import type {
  DynamicMonitorStatus,
  LiveMonitorStatus,
  XMonitorStatus,
} from '../api/types'
import { Icon, type IconName } from '../components/Icon'
import type { CheckDeltaSlot } from '../utils/dashboardSamples'

type BadgeTone = 'success' | 'warning' | 'danger' | 'neutral'

function formatCount(value: number | undefined | null): string {
  if (value == null) return '—'
  return value.toLocaleString('zh-CN')
}

function monitorTone(enabled: boolean | undefined): {
  label: string
  tone: BadgeTone
  dotClass: string
} {
  if (enabled == null) return { label: '—', tone: 'neutral', dotClass: 'bg-icon-muted' }
  return enabled
    ? { label: '运行中', tone: 'success', dotClass: 'bg-[var(--status-success-fg)]' }
    : { label: '已停止', tone: 'neutral', dotClass: 'bg-icon-muted' }
}

const DOT_ROWS = 5
const DOT_GAP = 7
const DOT_RADIUS = 1.75
const DOT_PAD = 1

function computeDotColsForWidth(width: number): number {
  const usable = width - (DOT_RADIUS * 2 + DOT_PAD * 2)
  if (usable <= 0) return 12
  return Math.max(12, Math.min(48, Math.floor(usable / DOT_GAP) + 1))
}

function describeAbnormalStatus(status: CheckDeltaSlot['status']): string {
  switch (status) {
    case 'reset':
      return '计数已重置'
    case 'gap':
      return '间隔过长'
    case 'missing':
      return '数据缺测'
    default:
      return ''
  }
}

/**
 * 固定高度的横向铺满点阵槽位：
 * - 未采样槽位以低对比背景点占位，首次刷新前后高度恒定，不引发卡片跳动；
 * - 计数重置、异常缺测与超长间隔不伪装为 0，在底行以空心标记区分并在无障碍文案中明示。
 */
function SessionDotMatrix({
  slots,
  colorVar,
  label,
  basisNote,
  compactOnMobile = false,
}: {
  slots: CheckDeltaSlot[]
  colorVar: string
  label: string
  basisNote: string
  compactOnMobile?: boolean
}) {
  const defaultCols = compactOnMobile ? 16 : 28
  const trackRef = useRef<HTMLDivElement>(null)
  const [measuredCols, setMeasuredCols] = useState<number | null>(null)

  useEffect(() => {
    const el = trackRef.current
    if (!el) return
    const updateCols = () => {
      const width = el.clientWidth
      if (width > 0) {
        setMeasuredCols(computeDotColsForWidth(width))
      }
    }
    updateCols()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(updateCols)
    observer.observe(el)
    return () => observer.disconnect()
  }, [])

  const cols = typeof measuredCols === 'number' && measuredCols > 0 ? measuredCols : defaultCols
  const visibleSlots = slots.slice(-cols)
  const emptyPrefix = Math.max(0, cols - visibleSlots.length)
  const paddedSlots: (CheckDeltaSlot | null)[] = [
    ...Array<null>(emptyPrefix).fill(null),
    ...visibleSlots,
  ]

  const okSlots = visibleSlots.filter(
    (item): item is CheckDeltaSlot & { delta: number } => item.status === 'ok' && item.delta !== null,
  )
  const resetCount = visibleSlots.filter((item) => item.status === 'reset').length
  const gapCount = visibleSlots.filter((item) => item.status === 'gap').length
  const missingCount = visibleSlots.filter((item) => item.status === 'missing').length
  const maxDelta = okSlots.reduce((acc, item) => Math.max(acc, item.delta), 1)
  const latestSlot = visibleSlots[visibleSlots.length - 1] ?? null

  const svgWidth = (cols - 1) * DOT_GAP + DOT_RADIUS * 2 + DOT_PAD * 2
  const svgHeight = (DOT_ROWS - 1) * DOT_GAP + DOT_RADIUS * 2 + DOT_PAD * 2

  const abnormalParts: string[] = []
  if (resetCount > 0) abnormalParts.push(`${resetCount} 次计数重置`)
  if (gapCount > 0) abnormalParts.push(`${gapCount} 次超长间隔`)
  if (missingCount > 0) abnormalParts.push(`${missingCount} 次数据缺测`)

  const accessibleSummary = (() => {
    if (visibleSlots.length === 0) {
      return `${label}会话采样点阵：当前尚未形成连续采样间隔（${basisNote}，已用背景点占位）`
    }
    const latestDesc = latestSlot
      ? latestSlot.status === 'ok' && latestSlot.delta !== null
        ? `最新增量 +${latestSlot.delta}`
        : `最新间隔${describeAbnormalStatus(latestSlot.status)}`
      : ''
    const abnormalDesc = abnormalParts.length > 0 ? `，另含${abnormalParts.join('、')}（未计作 0）` : ''
    return `${label}会话采样点阵：共 ${okSlots.length} 次有效间隔增量${latestDesc ? `，${latestDesc}` : ''}${abnormalDesc}（${basisNote}）`
  })()

  const leftCaption =
    visibleSlots.length === 0
      ? '会话采样'
      : okSlots.length > 0
        ? `采样 ${okSlots.length} 次`
        : '采样间隔异常'

  const rightCaption = (() => {
    if (!latestSlot) return compactOnMobile ? '采样中' : basisNote
    if (latestSlot.status === 'ok' && latestSlot.delta !== null) {
      return `+${latestSlot.delta}`
    }
    return describeAbnormalStatus(latestSlot.status)
  })()

  return (
    <div className="mt-2.5 flex flex-col gap-1">
      <div
        ref={trackRef}
        role="img"
        aria-label={accessibleSummary}
        className="flex h-[32px] w-full items-end overflow-hidden"
      >
        <svg
          width={svgWidth}
          height={svgHeight}
          viewBox={`0 0 ${svgWidth} ${svgHeight}`}
          aria-hidden="true"
          className="block max-w-full overflow-visible"
        >
          {paddedSlots.map((slot, colIndex) => {
            const cx = DOT_PAD + DOT_RADIUS + colIndex * DOT_GAP
            const isOk = slot !== null && slot.status === 'ok' && slot.delta !== null
            const isAbnormal = slot !== null && !isOk
            const deltaVal = isOk && slot.delta !== null ? slot.delta : 0
            const litRows =
              isOk && deltaVal > 0
                ? Math.max(1, Math.round((deltaVal / maxDelta) * DOT_ROWS))
                : 0

            return Array.from({ length: DOT_ROWS }, (_, rowIndex) => {
              const cy = DOT_PAD + DOT_RADIUS + rowIndex * DOT_GAP
              const fromBottom = DOT_ROWS - 1 - rowIndex
              if (slot === null) {
                return (
                  <circle
                    key={`${colIndex}-${rowIndex}`}
                    cx={cx}
                    cy={cy}
                    r={DOT_RADIUS}
                    fill="var(--dot-base)"
                    opacity={0.34}
                  />
                )
              }
              if (isAbnormal) {
                if (fromBottom === 0) {
                  return (
                    <circle
                      key={`${colIndex}-${rowIndex}`}
                      cx={cx}
                      cy={cy}
                      r={DOT_RADIUS - 0.35}
                      fill="none"
                      stroke="var(--icon-muted)"
                      strokeWidth="1"
                      opacity={0.75}
                    />
                  )
                }
                return (
                  <circle
                    key={`${colIndex}-${rowIndex}`}
                    cx={cx}
                    cy={cy}
                    r={DOT_RADIUS}
                    fill="var(--dot-base)"
                    opacity={0.22}
                  />
                )
              }
              const active = fromBottom < litRows
              const isZeroBaseline = isOk && deltaVal === 0 && fromBottom === 0
              return (
                <circle
                  key={`${colIndex}-${rowIndex}`}
                  cx={cx}
                  cy={cy}
                  r={DOT_RADIUS}
                  fill={active ? `var(${colorVar})` : 'var(--dot-base)'}
                  opacity={active ? 1 : isZeroBaseline ? 0.84 : 0.48}
                />
              )
            })
          })}
        </svg>
      </div>
      <div
        className="flex h-[15px] items-center justify-between gap-2 text-[11px] leading-[15px] text-muted-foreground tabular-nums"
        title={accessibleSummary}
      >
        <span className="truncate">{leftCaption}</span>
        <span
          className={`shrink-0 ${
            latestSlot?.status === 'ok' ? 'font-medium text-body' : ''
          }`}
        >
          {rightCaption}
        </span>
      </div>
    </div>
  )
}

function MonitorOverviewCard({
  icon,
  iconColor,
  title,
  status,
  checksTotal,
  highlightMetric,
  basisNote,
  slots,
  chartColorVar,
  compactOnMobile = false,
}: {
  icon: IconName
  iconColor: string
  title: string
  status: { label: string; tone: BadgeTone; dotClass: string }
  checksTotal: number | undefined | null
  highlightMetric: string
  basisNote: string
  slots: CheckDeltaSlot[]
  chartColorVar: string
  compactOnMobile?: boolean
}) {
  return (
    <div
      className={`metric-card flex min-h-[172px] flex-col justify-between px-3.5 pt-[14px] pb-3 sm:min-h-[184px] sm:px-5 ${
        compactOnMobile ? '' : 'max-sm:col-span-2'
      }`}
    >
      <div>
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <Icon name={icon} className={`size-4 shrink-0 ${iconColor}`} />
            <h3 className="truncate text-[13.5px] leading-5 font-medium text-body">{title}</h3>
          </div>
          <span
            className={`inline-flex shrink-0 items-center gap-1.5 rounded-full bg-muted px-2 py-0.5 text-[11px] font-medium text-body ${
              compactOnMobile ? 'max-sm:bg-transparent max-sm:px-0' : ''
            }`}
          >
            <span aria-hidden="true" className={`size-1.5 rounded-full ${status.dotClass}`} />
            <span className={compactOnMobile ? 'max-sm:sr-only' : ''}>{status.label}</span>
          </span>
        </div>

        <p
          className={`mt-2 font-semibold tracking-[-0.045em] tabular-nums text-foreground ${
            compactOnMobile ? 'metric-hero-value-compact' : 'metric-hero-value'
          }`}
        >
          {formatCount(checksTotal)}
        </p>

        <p
          className="mt-0.5 truncate text-xs leading-[18px] text-muted-foreground tabular-nums"
          title={`累计检查 · ${highlightMetric}（${basisNote}）`}
        >
          <span className={compactOnMobile ? 'hidden sm:inline' : ''}>累计检查 · </span>
          <span>{highlightMetric}</span>
        </p>
      </div>

      <SessionDotMatrix
        slots={slots}
        colorVar={chartColorVar}
        label={title}
        basisNote={basisNote}
        compactOnMobile={compactOnMobile}
      />
    </div>
  )
}

interface DashboardOverviewSectionProps {
  dynamicMonitor: DynamicMonitorStatus | null
  liveMonitor: LiveMonitorStatus | null
  xMonitor: XMonitorStatus | null
  dynamicSlots: CheckDeltaSlot[]
  liveSlots: CheckDeltaSlot[]
  xSlots: CheckDeltaSlot[]
}

export function DashboardOverviewSection({
  dynamicMonitor,
  liveMonitor,
  xMonitor,
  dynamicSlots,
  liveSlots,
  xSlots,
}: DashboardOverviewSectionProps) {
  return (
    <section
      aria-label="监控概览"
      className="grid grid-cols-2 gap-[var(--dashboard-gap)] pt-1 sm:grid-cols-3"
    >
      <MonitorOverviewCard
        icon="rss"
        iconColor="text-[var(--chart-orange)]"
        title="动态监控"
        status={monitorTone(dynamicMonitor?.enabled)}
        checksTotal={dynamicMonitor?.checks_total}
        highlightMetric={`${formatCount(dynamicMonitor?.new_dynamics_total)} 条新动态`}
        basisNote="不含首次基准"
        slots={dynamicSlots}
        chartColorVar="--chart-orange"
      />
      <MonitorOverviewCard
        icon="signal"
        iconColor="text-[var(--chart-blue)]"
        title="直播监控"
        status={monitorTone(liveMonitor?.enabled)}
        checksTotal={liveMonitor?.checks_total}
        highlightMetric={`${formatCount(liveMonitor?.live_rooms)} 间在播`}
        basisNote="当前在播数"
        slots={liveSlots}
        chartColorVar="--chart-blue"
        compactOnMobile
      />
      <MonitorOverviewCard
        icon="x"
        iconColor="text-foreground"
        title="推文监控"
        status={monitorTone(xMonitor?.enabled)}
        checksTotal={xMonitor?.checks_total}
        highlightMetric={`${formatCount(xMonitor?.new_tweets_total)} 条新推文`}
        basisNote="不含首次基准"
        slots={xSlots}
        chartColorVar="--chart-green"
        compactOnMobile
      />
    </section>
  )
}
