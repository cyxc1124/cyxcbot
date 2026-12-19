import { useRef, useState } from 'react'
import { abortPushBatch } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { batchStatusMeta } from './pushHelpers'

interface ActiveBatchBannerProps {
  batches: PushBatch[]
  onUpdated: (batch: PushBatch) => Promise<void> | void
}

export function ActiveBatchBanner({ batches, onUpdated }: ActiveBatchBannerProps) {
  const { showToast } = useToast()
  const [abortingIds, setAbortingIds] = useState<Set<number>>(() => new Set())
  const abortingRef = useRef<Set<number>>(new Set())

  const running = batches.filter((b) => b.status === 'running')
  if (running.length === 0) return null

  const handleAbort = async (batchId: number) => {
    if (abortingRef.current.has(batchId)) return
    abortingRef.current.add(batchId)
    setAbortingIds((prev) => new Set(prev).add(batchId))
    try {
      const res = await abortPushBatch(batchId)
      if (res.batch.status === 'aborted') {
        showToast(
          'success',
          `批次 #${batchId} 已中止，未完成消息已回到待发送（当前待处理 ${res.pending_count} 条）`,
        )
      } else {
        const meta = batchStatusMeta(res.batch.status)
        showToast(
          'info',
          `批次 #${batchId} 已结束（当前状态：${meta.label}，待处理 ${res.pending_count} 条）`,
        )
      }
      await onUpdated(res.batch)
    } catch (err) {
      showToast('error', formatApiError(err, '中止批次失败'))
    } finally {
      abortingRef.current.delete(batchId)
      setAbortingIds((prev) => {
        if (!prev.has(batchId)) return prev
        const next = new Set(prev)
        next.delete(batchId)
        return next
      })
    }
  }

  return (
    <div className="space-y-3" aria-live="polite">
      {running.map((batch) => {
        const done = batch.completed_items + batch.failed_items + batch.aborted_items
        const percent = batch.total_items > 0 ? Math.min(100, Math.round((done / batch.total_items) * 100)) : 0
        const status = batchStatusMeta(batch.status)
        const isAborting = abortingIds.has(batch.id) || batch.abort_requested
        return (
          <div key={batch.id} className="card border-primary/30 bg-brand-50/40 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className={status.className}>{status.label}</span>
                  <span className="text-sm font-semibold text-foreground">
                    补发批次 #{batch.id}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    操作人 {batch.created_by || '管理员'} · 间隔 {batch.interval_seconds} 秒 · {batch.at_all ? '开启 @全体' : '关闭 @全体'}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">
                  已处理 {done} / {batch.total_items} 条（完成 {batch.completed_items}，失败/待续 {batch.failed_items}，中止 {batch.aborted_items}）
                  {batch.started_at ? ` · 开始于 ${formatDateTime(batch.started_at)}` : ''}
                </p>
              </div>
              <button
                type="button"
                className="btn-danger px-3 py-1.5 text-xs"
                disabled={isAborting}
                onClick={() => void handleAbort(batch.id)}
              >
                {isAborting ? '正在中止…' : '中止批次'}
              </button>
            </div>
            <div className="h-2 w-full overflow-hidden rounded-full bg-secondary">
              <div
                className="h-full rounded-full bg-primary transition-[width] duration-300"
                style={{ width: `${percent}%` }}
              />
            </div>
          </div>
        )
      })}
    </div>
  )
}
