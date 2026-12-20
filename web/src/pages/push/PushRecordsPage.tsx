import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ApiClientError,
  getPushBatches,
  getPushRecords,
  getPushQueueItem,
  getPushSettings,
  releasePushItems,
} from '../../api/client'
import type {
  PushBatch,
  PushCategory,
  PushQueueItem,
  PushRecordListResponse,
  PushSettings,
} from '../../api/types'
import { ReleaseDialog } from './ReleaseDialog'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { Pagination } from '../../components/Pagination'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { usePushPolling } from './usePushPolling'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import {
  CATEGORY_OPTIONS,
  batchStatusMeta,
  channelLabel,
  eventTypeLabel,
  isRecordExpired,
  outcomeMeta,
  platformLabel,
  releaseFeedback,
  targetStatusMeta,
  targetTypeLabel,
} from './pushHelpers'

const PAGE_SIZE = 20

export function PushRecordsPage() {
  const { showToast } = useToast()

  const [triggerMode, setTriggerMode] = useState('')
  const [outcome, setOutcome] = useState('')
  const [category, setCategory] = useState<PushCategory>('all')
  const [searchInput, setSearchInput] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [page, setPage] = useState(1)

  const [snapshot, setData] = useState<PushRecordListResponse | null>(null)
  const [batches, setBatches] = useState<PushBatch[]>([])
  const [settings, setSettings] = useState<PushSettings | null>(null)

  const [reReleaseRecord, setReReleaseRecord] = useState<PushQueueItem | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const [loadingRecordId, setLoadingRecordId] = useState<number | null>(null)

  const readPage = useCallback(async (signal: AbortSignal) => {
    // 列表和批次状态可以先更新，设置读取不应延迟中止结果。
    const pageData = Promise.all([
      getPushRecords({
        trigger_mode: triggerMode || undefined,
        outcome: outcome || undefined,
        category,
        q: appliedSearch || undefined,
        page,
        page_size: PAGE_SIZE,
      }, signal),
      getPushBatches({ limit: 10 }, signal),
    ]).then(([recRes, batchRes]) => {
      if (signal.aborted) return
      const lastPage = Math.max(1, Math.ceil(recRes.total / PAGE_SIZE))
      if (!recRes.items.length && page > lastPage) {
        setPage(lastPage)
        return
      }
      setData(recRes)
      setBatches(batchRes.items)
      return batchRes.items.some((batch) => batch.status === 'running')
    })
    const [running, settingsRes] = await Promise.all([pageData, getPushSettings(signal)])
    if (!signal.aborted) setSettings(settingsRes)
    return running
  }, [appliedSearch, category, outcome, page, triggerMode])

  const { runningBatches, loading, hasPage, error, refresh, beginWrite, finishWrite } =
    usePushPolling(readPage, '加载发送记录失败')
  const data = hasPage ? snapshot : null
  const detailRequest = useRef<AbortController | null>(null)
  const cancelDetail = useCallback(() => {
    detailRequest.current?.abort()
    detailRequest.current = null
    setLoadingRecordId(null)
  }, [])
  useEffect(() => cancelDetail, [readPage, cancelDetail])

  const handleSearch = (event: React.FormEvent) => {
    event.preventDefault()
    setAppliedSearch(searchInput.trim())
    setPage(1)
  }

  const openReRelease = async (recordId: number, id: number | null) => {
    if (!id || submitting || detailRequest.current) return
    const request = new AbortController()
    detailRequest.current = request
    setLoadingRecordId(recordId)
    try {
      const item = await getPushQueueItem(id, request.signal)
      if (request.signal.aborted) return
      if (item.status !== 'pending' || item.handler_available === false) {
        showToast('error', item.handler_available === false
          ? '来源处理器未就绪，暂不能再次放行'
          : '消息状态已变化，请刷新后重新确认')
        void refresh()
        return
      }
      setReReleaseRecord(item)
    } catch (err) {
      if (!request.signal.aborted) showToast('error', formatApiError(err, '读取待发送消息失败'))
    } finally {
      if (detailRequest.current === request) {
        detailRequest.current = null
        setLoadingRecordId(null)
      }
    }
  }

  const handleConfirmReRelease = async (commandId: string, allowUncertain: boolean, expectedIntervalSeconds: number) => {
    if (submitting || !reReleaseRecord) return
    setSubmitError('')
    setSubmitting(true)
    beginWrite()
    let batch: PushBatch | null = null
    try {
      const res = await releasePushItems([reReleaseRecord], commandId, allowUncertain, expectedIntervalSeconds)
      batch = res.batch
      setReReleaseRecord(null)
      showToast(...releaseFeedback(res))
    } catch (err) {
      const message = formatApiError(err, '重新放行失败')
      if (err instanceof ApiClientError && err.status === 409) {
        showToast('error', message)
        setReReleaseRecord(null)
      } else {
        setSubmitError(message)
      }
    } finally {
      setSubmitting(false)
      void finishWrite(batch)
    }
  }

  const records = data?.items ?? []

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h2 className="text-2xl font-bold text-foreground">发送记录</h2>
          <p className="mt-1 text-sm text-muted-foreground">
            区分自动推送与人工补发，追踪每条消息的送达、部分完成、失败、中止、忽略及失效原因。
          </p>
        </div>
        <button type="button" className="btn-secondary" onClick={() => void refresh()}>
          刷新记录
        </button>
      </div>

      <ActiveBatchBanner
        batches={runningBatches}
        onUpdating={() => {
          cancelDetail()
          beginWrite()
        }}
        onUpdated={(batch) => {
          if (batch) setBatches((prev) => prev.map((b) => b.id === batch.id ? batch : b))
          return finishWrite(batch)
        }}
      />

      {batches.length > 0 && (
        <section className="card space-y-3">
          <h3 className="text-sm font-semibold text-foreground">最近人工补发批次</h3>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {batches.slice(0, 6).map((batch) => {
              const meta = batchStatusMeta(batch.status, batch.execution_phase)
              return (
                <div
                  key={batch.id}
                  className="rounded-xl border border-border bg-background/60 px-3 py-2.5 text-xs space-y-1"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-foreground">批次 #{batch.id}</span>
                    <span className={meta.className}>{meta.label}</span>
                  </div>
                  <p className="text-muted-foreground">
                    共 {batch.total_items} 条 · 完成 {batch.completed_items} · 失败/待续 {batch.failed_items} · 中止 {batch.aborted_items}
                  </p>
                  <p className="text-muted-foreground">
                    {formatDateTime(batch.created_at)} · {batch.created_by || '管理员'}
                  </p>
                  {batch.error && (
                    <p className="text-amber-700 dark:text-amber-300 break-words">{batch.error}</p>
                  )}
                </div>
              )
            })}
          </div>
        </section>
      )}

      {error && <LoadErrorBanner message={error} onRetry={() => void refresh()} />}

      <form onSubmit={handleSearch} className="card grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
        <div>
          <label htmlFor="rec-trigger" className="label text-xs">
            触发方式
          </label>
          <select
            id="rec-trigger"
            className="input"
            value={triggerMode}
            onChange={(e) => {
              setTriggerMode(e.target.value)
              setPage(1)
            }}
          >
            <option value="">全部</option>
            <option value="auto">自动推送</option>
            <option value="manual">人工补发 / 处理</option>
          </select>
        </div>

        <div>
          <label htmlFor="rec-outcome" className="label text-xs">
            处理结果
          </label>
          <select
            id="rec-outcome"
            className="input"
            value={outcome}
            onChange={(e) => {
              setOutcome(e.target.value)
              setPage(1)
            }}
          >
            <option value="">全部</option>
            <option value="success">成功</option>
            <option value="partial">部分完成 / 部分忽略</option>
            <option value="failed">失败</option>
            <option value="aborted">已中止</option>
            <option value="ignored">已忽略整条消息</option>
            <option value="expired">已失效</option>
          </select>
        </div>

        <div>
          <label htmlFor="rec-category" className="label text-xs">
            分类
          </label>
          <select
            id="rec-category"
            className="input"
            value={category}
            onChange={(e) => {
              setCategory(e.target.value as PushCategory)
              setPage(1)
            }}
          >
            {CATEGORY_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label htmlFor="rec-search" className="label text-xs">
            作者 / 房间 / 摘要
          </label>
          <input
            id="rec-search"
            type="text"
            className="input"
            placeholder="关键词筛选"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
          />
        </div>

        <div className="flex items-end">
          <button type="submit" className="btn-primary w-full">
            筛选
          </button>
        </div>
      </form>

      {loading && <PageLoading />}

      {data && records.length === 0 ? (
        <div className="card py-10 text-center text-sm text-muted-foreground">
          暂无匹配的发送记录。
        </div>
      ) : (
        <div className="space-y-3">
          {records.map((rec) => {
            const outMeta = outcomeMeta(rec.outcome, rec.action)
            const ignored = rec.action === 'ignore'
            const isExpired = !ignored && isRecordExpired(rec.outcome, rec.queue_item_status)
            return (
              <article key={rec.id} className="card space-y-3">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className={rec.trigger_mode === 'manual' ? 'badge-info' : 'badge-neutral'}>
                        {rec.trigger_mode === 'manual' ? '人工处理' : '自动推送'}
                      </span>
                      <span className={outMeta.className}>{outMeta.label}</span>
                      <span className="badge-neutral">{platformLabel(rec.platform)}</span>
                      <span className="badge-neutral">{eventTypeLabel(rec.event_type)}</span>
                      {rec.batch_id && (
                        <span className="text-xs text-muted-foreground">批次 #{rec.batch_id}</span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                      <span className="font-semibold text-foreground">
                        {rec.source_name || rec.source_key}
                      </span>
                      <span>时间：{formatDateTime(rec.created_at)}</span>
                      <span>操作者：{rec.actor || 'system'}</span>
                      {ignored ? (
                        <span>本次忽略 {rec.target_total} 个目标</span>
                      ) : (
                        <span>
                          目标：成功 {rec.target_succeeded} / 共 {rec.target_total}
                          {rec.target_failed > 0 ? ` · 失败 ${rec.target_failed}` : ''}
                          {rec.target_rejected > 0 ? ` · 平台拒绝 ${rec.target_rejected}` : ''}
                        </span>
                      )}
                      {rec.source_url && (
                        <a
                          href={rec.source_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="font-medium text-primary hover:underline"
                        >
                          查看原文
                        </a>
                      )}
                    </div>
                  </div>

                  <div className="shrink-0">
                    {rec.can_re_release && !isExpired ? (
                      <button
                        type="button"
                        className="btn-primary min-h-9 px-3 py-1.5 text-xs"
                        disabled={submitting || loadingRecordId !== null}
                        aria-busy={loadingRecordId === rec.id}
                        onClick={() => void openReRelease(rec.id, rec.queue_item_id)}
                      >
                        {loadingRecordId === rec.id ? '读取中…' : '再次放行'}
                      </button>
                    ) : rec.re_release_blocked_reason ? (
                      <span className="badge-neutral">{rec.re_release_blocked_reason}</span>
                    ) : isExpired ? (
                      <span className="badge-neutral">已失效，不可放行</span>
                    ) : null}
                  </div>
                </div>

                {rec.summary && (
                  <p className="text-sm text-foreground break-words whitespace-pre-wrap">{rec.summary}</p>
                )}

                {rec.reason && (
                  <p className="rounded-xl bg-secondary/60 px-3 py-2 text-xs text-muted-foreground break-words">
                    原因：{rec.reason}
                  </p>
                )}

                {rec.targets.length > 0 && (
                  <div className="flex flex-wrap gap-2 pt-1">
                    {rec.targets.map((target, index) => {
                      const tMeta = targetStatusMeta(target.status)
                      return (
                        <span
                          key={`${target.target_type}-${target.target_id}-${index}`}
                          className="inline-flex max-w-full flex-wrap items-center gap-1.5 rounded-lg border border-border px-2.5 py-1 text-xs"
                        >
                          <span className="font-mono text-foreground break-all">
                            [{channelLabel(target.channel)}] {targetTypeLabel(target.target_type)} {target.target_id}
                          </span>
                          <span className={tMeta.className}>{ignored && '忽略前'}{tMeta.label}</span>
                          {(target.total_parts || target.part_progress > 0) && (
                            <span>分段进度：{target.part_progress}{target.total_parts ? ` / ${target.total_parts}` : ''}</span>
                          )}
                          {target.error && (
                            <span className="text-red-600 dark:text-red-400 break-words">({target.error})</span>
                          )}
                        </span>
                      )
                    })}
                  </div>
                )}
              </article>
            )
          })}
        </div>
      )}

      {data && data.total > 0 && (
        <Pagination page={page} pageSize={PAGE_SIZE} total={data.total} onPageChange={setPage} />
      )}

      {reReleaseRecord && (
        <ReleaseDialog
          selection={[reReleaseRecord]}
          intervalSeconds={settings?.push_target_interval_seconds ?? 15}
          submitting={submitting}
          retry
          error={submitError}
          onCancel={() => {
            setReReleaseRecord(null)
            setSubmitError('')
          }}
          onConfirm={handleConfirmReRelease}
        />
      )}
    </div>
  )
}
