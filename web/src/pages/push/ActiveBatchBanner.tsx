import { useEffect, useRef } from 'react'
import { useMutation, useMutationState, useQueryClient } from '@tanstack/react-query'
import { abortPushBatch } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { Icon } from '../../components/Icon'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { batchStatusMeta } from './pushHelpers'
import { isStopping, keys, rememberUnconfirmedAbort } from './queries'

interface ActiveBatchBannerProps {
  batches: PushBatch[]
  notice?: string
  onUpdating?: () => void
  onUpdated: (batch?: PushBatch) => Promise<void> | void
}

export function ActiveBatchBanner({ batches, notice, onUpdating, onUpdated }: ActiveBatchBannerProps) {
  const { showToast } = useToast()
  const client = useQueryClient()
  const abort = useMutation({
    mutationKey: keys.abort, networkMode: 'always', mutationFn: abortPushBatch,
    onSettled: (result, error, batchId) => {
      const active = client.getQueryData<PushBatch[]>(keys.running)?.find(b => b.id === batchId)
      if (error && active && !isStopping(active)) rememberUnconfirmedAbort(client, batchId)
      const batch = result?.batch
      // 切换页面后仍向原路由的客户端交付回执，提示只留在发起页面。
      void onUpdated(batch && ['running', 'aborted', 'completed', 'partial', 'failed'].includes(batch.status)
        ? batch : undefined)
    },
  })
  const abortingIds = useMutationState({
    filters: { mutationKey: keys.abort, status: 'pending' },
    select: mutation => mutation.state.variables,
  })
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const running = batches.filter((b) => b.status === 'running')
  if (!notice && running.length === 0) return null

  const handleAbort = async (batchId: number) => {
    const current = () => client.getQueryData<PushBatch[]>(keys.running)?.find(b => b.id === batchId)
    const target = current()
    if (!target || isStopping(target) || client.isMutating({
      mutationKey: keys.abort, predicate: mutation => mutation.state.variables === batchId,
    })) return
    onUpdating?.()
    try {
      const res = await abort.mutateAsync(batchId)
      const { batch } = res
      if (!mounted.current || (batch.status === 'running' && !current())) return
      if (batch.status === 'running') {
        showToast('info', isStopping(batch)
          ? `批次 #${batchId} 正在中止，等待在途投递结束`
          : `批次 #${batchId} 仍在运行，请刷新后核实中止结果`)
      } else if (batch.status === 'aborted') {
        showToast(
          'success',
          `批次 #${batchId} 已中止，请在待发送中核对剩余目标及送达待核实的消息`,
        )
      } else if (['completed', 'partial', 'failed'].includes(batch.status)) {
        const meta = batchStatusMeta(batch.status)
        showToast(
          'info',
          `批次 #${batchId} 已结束（${meta.label}）`,
        )
      } else {
        showToast('error', `批次 #${batchId} 状态未知，请刷新后核实中止结果`)
      }
    } catch (err) {
      const active = current()
      if (!active || isStopping(active)) return
      if (mounted.current) showToast('error', formatApiError(err, '中止结果未知，请刷新后核实'))
    }
  }

  return (
    <div className="space-y-2.5" aria-live="polite">
      {notice && (
        <p
          role="status"
          className="flex items-start gap-2 rounded-[11px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs leading-5 text-[var(--status-warning-fg)]"
        >
          <Icon name="warning" className="mt-0.5 size-4 shrink-0" />
          <span className="min-w-0 break-words">{notice}</span>
        </p>
      )}
      {running.map((batch) => {
        const done = batch.completed_items + batch.failed_items + batch.aborted_items
        const percent = batch.total_items > 0 ? Math.min(100, Math.round((done / batch.total_items) * 100)) : 0
        const status = batchStatusMeta(batch.status, batch.execution_phase)
        const stopping = isStopping(batch)
        const submitting = abortingIds.includes(batch.id)
        return (
          <div key={batch.id} className="card space-y-3 border-[var(--status-info-fg)]/25 p-4">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className={status.className}>{status.label}</span>
                  <span className="text-sm font-semibold text-foreground tabular-nums">
                    补发批次 #{batch.id}
                  </span>
                  <span className="text-xs text-muted-foreground tabular-nums break-words">
                    操作人 {batch.created_by || '管理员'} · 间隔 {batch.interval_seconds} 秒 · {batch.at_all ? '开启 @全体' : '关闭 @全体'}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground tabular-nums break-words">
                  已处理 {done} / {batch.total_items} 条（完成 {batch.completed_items}，失败/待续 {batch.failed_items}，中止 {batch.aborted_items}）
                  {batch.started_at ? ` · 开始于 ${formatDateTime(batch.started_at)}` : ''}
                </p>
              </div>
              <button
                type="button"
                className="btn-danger btn-compact shrink-0 self-start"
                disabled={stopping || submitting}
                onClick={() => void handleAbort(batch.id)}
              >
                {stopping ? '正在中止…' : submitting ? '提交中止请求…' : '中止批次'}
              </button>
            </div>
            <div className="flex items-center gap-2.5">
              <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
                <div
                  className="h-full rounded-full bg-[var(--chart-blue)] transition-[width] duration-300"
                  style={{ width: `${percent}%` }}
                />
              </div>
              <span className="shrink-0 text-[11px] font-medium text-muted-foreground tabular-nums">
                {percent}%
              </span>
            </div>
          </div>
        )
      })}
    </div>
  )
}
