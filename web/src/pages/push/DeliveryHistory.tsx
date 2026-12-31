import { useQuery } from '@tanstack/react-query'
import { getPushQueueItem } from '../../api/client'
import type { PushQueueItem } from '../../api/types'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { attemptStatusLabel, channelLabel, outcomeMeta, partLabel, targetTypeLabel } from './pushHelpers'

export function DeliveryHistory({ item }: { item: PushQueueItem }) {
  // 分段回执会推进 progress_version，但不会改变管理员确认的消息版本。
  const { data: detail, error, failureReason } = useQuery({
    queryKey: ['push', 'detail', item.id, item.version, item.progress_version],
    queryFn: ({ signal }) => getPushQueueItem(item.id, signal),
    refetchInterval: (item.target_counts.sending ?? 0) > 0 ? 2000 : false,
    retry: 1,
    gcTime: 0,
  })

  const failure = error ?? (!detail && failureReason)
  if (failure) {
    return (
      <p
        className="rounded-[9px] bg-[var(--status-danger-bg)] px-3 py-2 text-xs text-[var(--status-danger-fg)]"
        role="alert"
      >
        {formatApiError(failure, '读取历史记录失败')}
      </p>
    )
  }
  if (!detail) return <p className="text-xs text-muted-foreground">正在读取投递记录…</p>
  if (detail.version !== item.version) {
    return (
      <p
        className="rounded-[9px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs text-[var(--status-warning-fg)]"
        role="alert"
      >
        消息状态已变化，请刷新列表以查看最新记录
      </p>
    )
  }
  const { records, delivery_attempts: attempts = [] } = detail
  if (!records.length && !attempts.length) return null
  return (
    <div className="space-y-2.5 rounded-[11px] border border-border bg-surface-subtle p-3 text-xs">
      <div className="font-medium text-foreground">历史尝试记录</div>
      {attempts.length > 0 && (
        <div
          className="max-h-48 divide-y divide-border/70 overflow-y-auto rounded-[8px] border border-border bg-surface-record px-2.5"
          aria-label="最近分段投递记录"
        >
          {attempts.map((attempt, index) => (
            <div key={index} className="flex flex-wrap items-center gap-x-2.5 gap-y-1 py-1.5 tabular-nums">
              <span className="text-muted-foreground">
                {formatDateTime(attempt.updated_at)} · 批次 #{attempt.batch_id}
              </span>
              <span className="font-mono text-foreground break-all">
                [{channelLabel(attempt.channel)}] {targetTypeLabel(attempt.target_type)} {attempt.target_id}
              </span>
              <span className="text-muted-foreground">{partLabel(attempt.part_key)}</span>
              <span className="font-medium text-body">{attemptStatusLabel(attempt.status)}</span>
            </div>
          ))}
        </div>
      )}
      {records.length > 0 && (
        <div className="space-y-1.5">
          {records.slice(0, 5).map((rec) => {
            const meta = outcomeMeta(rec.outcome, rec.action, rec.targets_incomplete)
            return (
              <div
                key={rec.id}
                className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-[8px] border border-border/80 bg-surface-record px-2.5 py-1.5 text-muted-foreground tabular-nums"
              >
                <span className={meta.className}>{meta.label}</span>
                <span>{formatDateTime(rec.created_at)}</span>
                <span>操作人：{rec.actor || '系统'}</span>
                {rec.targets_incomplete && (
                  <span className="text-[var(--status-warning-fg)]">目标明细不完整，请核实送达情况</span>
                )}
                {rec.reason && <span className="text-body break-words">· {rec.reason}</span>}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
