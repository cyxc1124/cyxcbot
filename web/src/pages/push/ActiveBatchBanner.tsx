import { useEffect, useRef, useState } from 'react'
import { abortPushBatch, getPushBatch } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { batchStatusMeta } from './pushHelpers'
import { isStopping } from './queries'

interface ActiveBatchBannerProps {
  batches: PushBatch[]
  notice?: string
  onUpdating?: () => void
  onUpdated: (batch?: PushBatch) => Promise<void> | void
}

export function ActiveBatchBanner({ batches, notice, onUpdating, onUpdated }: ActiveBatchBannerProps) {
  const { showToast } = useToast()
  const [abortingIds, setAbortingIds] = useState<Set<number>>(() => new Set())
  const abortingRef = useRef<Set<number>>(new Set())
  const latest = useRef(batches)
  useEffect(() => { latest.current = batches }, [batches])

  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const running = batches.filter((b) => b.status === 'running')
  if (!notice && running.length === 0) return null

  const handleAbort = async (batchId: number) => {
    if (abortingRef.current.has(batchId)) return
    abortingRef.current.add(batchId)
    setAbortingIds((prev) => new Set(prev).add(batchId))
    onUpdating?.()
    let batch: PushBatch | undefined
    try {
      const res = await abortPushBatch(batchId)
      if (!mounted.current) return
      if (res.batch.status === 'running' && !latest.current.some(b => b.id === batchId)) return
      batch = res.batch
      if (batch.status === 'running') {
        showToast('info', isStopping(batch)
          ? `批次 #${batchId} 正在中止，等待在途投递结束`
          : `批次 #${batchId} 仍在运行，请刷新后核实中止结果`)
      } else if (batch.status === 'aborted') {
        showToast(
          'success',
          `批次 #${batchId} 已中止，请在待发送中核对剩余目标及送达待核实的消息（全局待处理 ${res.pending_count} 条）`,
        )
      } else if (['completed', 'partial', 'failed'].includes(batch.status)) {
        const meta = batchStatusMeta(batch.status)
        showToast(
          'info',
          `批次 #${batchId} 已结束（当前状态：${meta.label}，待处理 ${res.pending_count} 条）`,
        )
      } else {
        showToast('error', `批次 #${batchId} 状态未知，请刷新后核实中止结果`)
        batch = undefined
      }
    } catch (err) {
      const current = latest.current.find(b => b.id === batchId)
      if (!mounted.current || !current || isStopping(current)) return
      showToast('error', formatApiError(err, '中止结果未知，请刷新后核实'))
      // 单批次复核独立于列表轮询；即使复核也卡住，仍允许手动重试。
      void getPushBatch(batchId).then(checked => {
        if (mounted.current && (checked.status !== 'running' || isStopping(checked))) void onUpdated(checked)
      }, () => { /* 列表继续轮询 */ })
    } finally {
      abortingRef.current.delete(batchId)
      if (mounted.current) setAbortingIds((prev) => {
        const next = new Set(prev)
        next.delete(batchId)
        return next
      })
      // POST 已结束，重新核实批次时无需锁住按钮等待页面的其他读取。
      void onUpdated(batch)
    }
  }

  return (
    <div className="space-y-3" aria-live="polite">
      {notice && (
        <p role="status" className="rounded-xl bg-amber-500/10 px-4 py-3 text-sm text-amber-800 dark:text-amber-300">
          {notice}
        </p>
      )}
      {running.map((batch) => {
        const done = batch.completed_items + batch.failed_items + batch.aborted_items
        const percent = batch.total_items > 0 ? Math.min(100, Math.round((done / batch.total_items) * 100)) : 0
        const status = batchStatusMeta(batch.status, batch.execution_phase)
        const stopping = isStopping(batch)
        const submitting = abortingIds.has(batch.id)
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
                disabled={stopping || submitting}
                onClick={() => void handleAbort(batch.id)}
              >
                {stopping ? '正在中止…' : submitting ? '提交中止请求…' : '中止批次'}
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
