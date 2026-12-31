import type { MonitorPollSchedule } from '../utils/monitorPollSchedule'
import { formatRequestsPerSecond, strategyLabel } from '../utils/monitorPollSchedule'

interface MonitorPollScheduleCardProps {
  title: string
  schedule: MonitorPollSchedule
  emptyHint?: string
  compact?: boolean
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[9px] border border-border bg-background px-3 py-2">
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className="mt-0.5 text-sm font-semibold tabular-nums text-foreground">{value}</div>
    </div>
  )
}

export function MonitorPollScheduleCard({
  title,
  schedule,
  compact = false,
  emptyHint = '暂无订阅目标，不会产生 API 请求。',
}: MonitorPollScheduleCardProps) {
  if (schedule.target_count <= 0) {
    return (
      <div className="rounded-[10px] border border-dashed border-border bg-surface-subtle px-4 py-3 text-xs text-muted-foreground">
        <div className="font-medium text-foreground">{title}</div>
        <p className="mt-1">{emptyHint}</p>
      </div>
    )
  }

  const modeDetail =
    schedule.strategy === 'stagger'
      ? `每 ${schedule.tick_interval_seconds} 秒检查 1 个 UP 主`
      : schedule.strategy === 'websocket_primary'
        ? `WebSocket 实时检测；API 备用每 ${schedule.poll_interval_seconds ?? schedule.per_target_cycle_seconds} 秒轮询一轮`
        : `每 ${schedule.poll_interval_seconds ?? schedule.configured_interval_seconds} 秒批量检查一轮`

  if (compact) {
    return (
      <div>
        <details className="rounded-[10px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs text-muted-foreground">
          <summary className="cursor-pointer leading-relaxed font-medium text-body focus-visible:outline-2 focus-visible:outline-ring">
            {schedule.target_count} 个监控目标 · {modeDetail} · 平均 {formatRequestsPerSecond(schedule.requests_per_second_avg)}
          </summary>
          <div className="mt-3 space-y-2.5 border-t border-border pt-3">
            <p className="font-medium text-foreground">{title} · {strategyLabel(schedule.strategy)}</p>
            <div className="grid gap-2 sm:grid-cols-2">
              <Metric label="峰值请求频率" value={formatRequestsPerSecond(schedule.requests_per_second_peak)} />
              <Metric label="每人检查周期" value={`约 ${Math.round(schedule.per_target_cycle_seconds)} 秒`} />
            </div>
            <p>
              设置周期：{schedule.configured_interval_seconds} 秒（{schedule.meets_configured_interval ? '可达' : '已放宽'}）。峰值为最密集时的 API 请求速度（预估）。
            </p>
          </div>
        </details>
        {schedule.warning && (
          <p className="mt-2 text-xs text-[var(--status-warning-fg)]">{schedule.warning}</p>
        )}
      </div>
    )
  }

  return (
    <div className="space-y-3 rounded-[10px] border border-border bg-surface-subtle px-4 py-3.5">
      <div>
        <div className="text-sm font-semibold text-foreground">{title}</div>
        <p className="mt-0.5 text-xs text-muted-foreground">
          {strategyLabel(schedule.strategy)} · {schedule.target_count} 个目标 · {modeDetail}
        </p>
      </div>

      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <Metric
          label="平均请求频率（预估）"
          value={formatRequestsPerSecond(schedule.requests_per_second_avg)}
        />
        <Metric
          label="峰值请求频率（预估）"
          value={formatRequestsPerSecond(schedule.requests_per_second_peak)}
        />
        <Metric
          label="每人检查周期"
          value={`约 ${Math.round(schedule.per_target_cycle_seconds)} 秒`}
        />
        <Metric
          label="设置周期"
          value={
            schedule.meets_configured_interval
              ? `${schedule.configured_interval_seconds} 秒（可达）`
              : `${schedule.configured_interval_seconds} 秒（已放宽）`
          }
        />
      </div>

      {schedule.warning ? (
        <p className="text-xs text-[var(--status-warning-fg)]">{schedule.warning}</p>
      ) : (
        <p className="text-xs text-muted-foreground">
          峰值频率表示最密集时的 API 请求速度；平均频率按完整轮询周期估算。
        </p>
      )}
    </div>
  )
}
