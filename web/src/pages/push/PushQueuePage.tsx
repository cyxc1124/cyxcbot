import { useCallback, useEffect, useState } from 'react'
import {
  ApiClientError,
  getPushQueue,
  getPushQueueItem,
  getPushSettings,
  getPushSummary,
  ignorePushItems,
  releasePushItems,
} from '../../api/client'
import type {
  PushBatch,
  PushCategory,
  PushQueueDetailResponse,
  PushQueueItem,
  PushQueueListResponse,
  PushSettings,
  PushSummary,
} from '../../api/types'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { Pagination } from '../../components/Pagination'
import { useToast } from '../../contexts/ToastContext'
import { usePushPolling } from './usePushPolling'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { ReleaseDialog } from './ReleaseDialog'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import {
  CATEGORY_OPTIONS,
  actionStatusSummary,
  attemptStatusLabel,
  channelLabel,
  enqueueReasonLabel,
  eventTypeLabel,
  mediaStatusMeta,
  outcomeMeta,
  partLabel,
  platformLabel,
  type QueueSelection,
  reconcileSelection,
  selectAllVisible,
  summarizeSelection,
  targetStatusMeta,
  targetTypeLabel,
  toggleSelectedItem,
} from './pushHelpers'

const PAGE_SIZE = 20

function toIsoParam(localDatetime: string): string | undefined {
  if (!localDatetime.trim()) return undefined
  const date = new Date(localDatetime)
  if (Number.isNaN(date.getTime())) return undefined
  return date.toISOString()
}

function DeliveryHistory({ item }: { item: PushQueueItem }) {
  const [detail, setDetail] = useState<PushQueueDetailResponse | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    const request = new AbortController()
    void getPushQueueItem(item.id, request.signal)
      .then((response) => {
        if (request.signal.aborted) return
        if (response.version === item.version) setDetail(response)
        else setError('消息状态已变化，请刷新列表以查看最新记录')
      })
      .catch((err) => {
        if (!request.signal.aborted) setError(formatApiError(err, '读取历史记录失败'))
      })
    return () => request.abort()
  }, [item.id, item.version])

  if (error) return <p className="text-xs text-muted-foreground" role="alert">{error}</p>
  if (!detail) return <p className="text-xs text-muted-foreground">正在读取投递记录…</p>
  const { records, delivery_attempts: attempts = [] } = detail
  if (!records.length && !attempts.length) return null
  return (
    <div className="rounded-xl border border-border bg-background/40 px-3 py-2 text-xs space-y-1">
      <div className="font-medium text-foreground">历史尝试记录</div>
      {attempts.length > 0 && (
        <div className="max-h-48 divide-y divide-border overflow-auto" aria-label="最近分段投递记录">
          {attempts.map((attempt, index) => (
            <div key={index} className="flex flex-wrap items-center gap-2 py-1.5">
              <span>{formatDateTime(attempt.updated_at)} · 批次 #{attempt.batch_id}</span>
              <span className="break-all">
                [{channelLabel(attempt.channel)}] {targetTypeLabel(attempt.target_type)} {attempt.target_id}
              </span>
              <span>{partLabel(attempt.part_key)}</span>
              <span className="font-medium">{attemptStatusLabel(attempt.status)}</span>
            </div>
          ))}
        </div>
      )}
      {records.slice(0, 5).map((rec) => {
        const meta = outcomeMeta(rec.outcome, rec.action)
        return (
          <div key={rec.id} className="flex flex-wrap items-center gap-2 text-muted-foreground">
            <span className={meta.className}>{meta.label}</span>
            <span>{formatDateTime(rec.created_at)}</span>
            <span>操作人：{rec.actor || '系统'}</span>
            {rec.reason && <span className="break-words">· {rec.reason}</span>}
          </div>
        )
      })}
    </div>
  )
}

export function PushQueuePage() {
  const { showToast } = useToast()

  const [category, setCategory] = useState<PushCategory>('all')
  const [searchInput, setSearchInput] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [startTimeInput, setStartTimeInput] = useState('')
  const [endTimeInput, setEndTimeInput] = useState('')
  const [appliedStartTime, setAppliedStartTime] = useState('')
  const [appliedEndTime, setAppliedEndTime] = useState('')
  const [page, setPage] = useState(1)

  const [snapshot, setQueue] = useState<PushQueueListResponse | null>(null)
  const [summary, setSummary] = useState<PushSummary | null>(null)
  const [settings, setSettings] = useState<PushSettings | null>(null)

  const [selection, setSelection] = useState<QueueSelection>(() => new Map())
  const [expandedIds, setExpandedIds] = useState<Set<number>>(() => new Set())

  // 后台轮询可能改变分页，展示与提交都使用打开确认框时的选择和版本。
  const [releaseSelection, setReleaseSelection] = useState<PushQueueItem[] | null>(null)
  const [ignoreSelection, setIgnoreSelection] = useState<PushQueueItem[] | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const ignoreSummary = summarizeSelection(ignoreSelection ?? [])

  const readPage = useCallback(async (signal: AbortSignal) => {
    const [queueRes, summaryRes, settingsRes] = await Promise.all([
      getPushQueue({
        status: 'pending',
        category,
        q: appliedSearch || undefined,
        start_time: toIsoParam(appliedStartTime),
        end_time: toIsoParam(appliedEndTime),
        page,
        page_size: PAGE_SIZE,
      }, signal),
      getPushSummary(signal),
      getPushSettings(signal),
    ])
    if (signal.aborted) return
    const lastPage = Math.max(1, Math.ceil(queueRes.total / PAGE_SIZE))
    if (queueRes.items.length === 0 && page > lastPage) {
      setSelection(new Map())
      setPage(lastPage)
      return
    }
    setQueue(queueRes)
    setSummary(summaryRes)
    setSettings(settingsRes)
    setSelection((prev) => reconcileSelection(prev, queueRes.items))
  }, [appliedEndTime, appliedSearch, appliedStartTime, category, page])

  const { runningBatches, loading, hasPage, error, refresh, beginWrite, finishWrite } =
    usePushPolling(readPage, '加载待发送队列失败')
  const queue = hasPage ? snapshot : null
  const items = queue?.items ?? []
  const selectedItems = items.filter((item) => selection.get(item.id) === item.version)

  const handleCategoryChange = (next: PushCategory) => {
    setCategory(next)
    setPage(1)
    setSelection(new Map())
  }

  const handleApplyFilters = (event: React.FormEvent) => {
    event.preventDefault()
    const startIso = toIsoParam(startTimeInput)
    const endIso = toIsoParam(endTimeInput)
    if (startIso && endIso && startIso > endIso) {
      showToast('error', '开始时间不能晚于结束时间')
      return
    }
    setAppliedSearch(searchInput.trim())
    setAppliedStartTime(startTimeInput)
    setAppliedEndTime(endTimeInput)
    setPage(1)
    setSelection(new Map())
  }

  const handleResetFilters = () => {
    setCategory('all')
    setSearchInput('')
    setAppliedSearch('')
    setStartTimeInput('')
    setEndTimeInput('')
    setAppliedStartTime('')
    setAppliedEndTime('')
    setPage(1)
    setSelection(new Map())
  }

  const toggleExpand = (id: number) => {
    setExpandedIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const confirmRelease = async (commandId: string, allowUncertain: boolean, expectedIntervalSeconds: number) => {
    if (submitting || !releaseSelection?.length) return
    setSubmitError('')
    setSubmitting(true)
    beginWrite()
    let batch: PushBatch | null = null
    try {
      const res = await releasePushItems(releaseSelection, commandId, allowUncertain, expectedIntervalSeconds)
      batch = res.batch
      setReleaseSelection(null)
      setSelection(new Map())
      const conflicts = res.results.filter((r) => r.status !== 'accepted')
      if (res.accepted_ids.length > 0 && conflicts.length === 0) {
        showToast('success', `已提交放行 ${res.accepted_ids.length} 条消息（间隔 ${res.interval_seconds} 秒，关闭 @全体）${actionStatusSummary(res.results)}`)
      } else if (res.accepted_ids.length > 0 && conflicts.length > 0) {
        showToast(
          'info',
          `已提交放行 ${res.accepted_ids.length} 条${actionStatusSummary(res.results)}。${conflicts.length} 条未执行（${conflicts[0].message}）`,
        )
      } else {
        showToast('error', conflicts[0]?.message || '所选消息当前无法放行，请刷新后重试')
      }
    } catch (err) {
      const message = formatApiError(err, '提交放行失败')
      if (err instanceof ApiClientError && err.status === 409) {
        showToast('error', message)
        setReleaseSelection(null)
        setSelection(new Map())
      } else {
        setSubmitError(message)
      }
    } finally {
      setSubmitting(false)
      void finishWrite(batch)
    }
  }

  const confirmIgnore = async () => {
    if (submitting || !ignoreSelection?.length) return
    setSubmitError('')
    setSubmitting(true)
    beginWrite()
    try {
      const res = await ignorePushItems(ignoreSelection)
      setIgnoreSelection(null)
      setSelection(new Map())
      const conflicts = res.results.filter((r) => r.status !== 'ignored')
      if (res.ignored_ids.length > 0 && conflicts.length === 0) {
        showToast('success', `已忽略 ${res.ignored_ids.length} 条消息的待处理目标${actionStatusSummary(res.results)}`)
      } else if (res.ignored_ids.length > 0) {
        showToast(
          'info',
          `已忽略 ${res.ignored_ids.length} 条消息的待处理目标${actionStatusSummary(res.results)}。${conflicts.length} 条状态已变化（${conflicts[0].message}）`,
        )
      } else {
        showToast('error', conflicts[0]?.message || '所选消息已被其他管理员处理')
      }
    } catch (err) {
      const message = formatApiError(err, '忽略操作失败')
      if (err instanceof ApiClientError && err.status === 409) {
        showToast('error', message)
        setIgnoreSelection(null)
        setSelection(new Map())
      } else {
        setSubmitError(message)
      }
    } finally {
      setSubmitting(false)
      void finishWrite()
    }
  }

  const handleKeepItem = (item: PushQueueItem) => {
    setSelection((prev) => {
      if (!prev.has(item.id)) return prev
      const next = new Map(prev)
      next.delete(item.id)
      return next
    })
    showToast('info', '该消息已继续保留在待发送队列中')
  }

  const offlineChannels = Object.values(summary?.channels ?? {}).filter((ch) => !ch.available)
  const pendingTotal = queue?.pending_total ?? summary?.pending_count
  const allVisibleSelected = items.length > 0 && selectedItems.length === items.length
  const intervalSeconds = settings?.push_target_interval_seconds ?? 15

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-2xl font-bold text-foreground">待发送</h2>
            {pendingTotal != null && <span className={pendingTotal > 0 ? 'badge-warning' : 'badge-neutral'}>
              待处理 {pendingTotal} 条
            </span>}
          </div>
          <p className="mt-1 text-sm text-muted-foreground">
            离线积压与超时的历史消息在此等待管理员决定。接收范围由原订阅关系确定且只读，已送达的目标和分段不会重发。
          </p>
        </div>
        <button type="button" className="btn-secondary" onClick={() => void refresh()}>
          刷新列表
        </button>
      </div>

      {offlineChannels.length > 0 && (
        <div
          role="status"
          className="rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-800 dark:text-amber-300"
        >
          当前离线通道：{offlineChannels.map((ch) => channelLabel(ch.channel)).join('、')}。
          发往离线通道的目标将无法立即送达，放行后未完成部分会留在待发送队列中。
        </div>
      )}

      <ActiveBatchBanner batches={runningBatches} onUpdating={beginWrite} onUpdated={finishWrite} />

      {error && <LoadErrorBanner message={error} onRetry={() => void refresh()} />}

      <div className="card space-y-4">
        <div className="flex flex-wrap items-center gap-2" role="tablist" aria-label="消息分类">
          {CATEGORY_OPTIONS.map((opt) => (
            <button
              key={opt.value}
              type="button"
              role="tab"
              aria-selected={category === opt.value}
              onClick={() => handleCategoryChange(opt.value)}
              className={
                category === opt.value
                  ? 'btn-primary min-h-9 px-3.5 py-1.5 text-xs'
                  : 'btn-secondary min-h-9 px-3.5 py-1.5 text-xs'
              }
            >
              {opt.label}
            </button>
          ))}
        </div>

        <form onSubmit={handleApplyFilters} className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <label htmlFor="push-search" className="label text-xs">
              作者 / 房间 / 摘要
            </label>
            <input
              id="push-search"
              type="text"
              className="input"
              placeholder="输入昵称、UID、房间号或正文"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="push-start-time" className="label text-xs">
              开始时间
            </label>
            <input
              id="push-start-time"
              type="datetime-local"
              className="input"
              value={startTimeInput}
              onChange={(e) => setStartTimeInput(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="push-end-time" className="label text-xs">
              结束时间
            </label>
            <input
              id="push-end-time"
              type="datetime-local"
              className="input"
              value={endTimeInput}
              onChange={(e) => setEndTimeInput(e.target.value)}
            />
          </div>
          <div className="flex items-end gap-2">
            <button type="submit" className="btn-primary flex-1">
              筛选
            </button>
            <button type="button" className="btn-secondary" onClick={handleResetFilters}>
              重置
            </button>
          </div>
        </form>
      </div>

      {loading && <PageLoading />}

      {items.length > 0 && (
        <div className="card flex flex-wrap items-center justify-between gap-3 py-4">
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <label className="inline-flex cursor-pointer items-center gap-2 font-medium text-foreground">
              <input
                type="checkbox"
                className="size-4 rounded border-input accent-primary"
                checked={allVisibleSelected}
                onChange={(e) =>
                  setSelection(e.target.checked ? selectAllVisible(items) : new Map())
                }
              />
              全选本页
            </label>
            <span className="text-muted-foreground">
              已选 <strong className="text-foreground">{selectedItems.length}</strong> 条，
              未选 <strong className="text-foreground">{Math.max(0, items.length - selectedItems.length)}</strong> 条
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="btn-ghost px-3 py-1.5 text-xs"
              disabled={selectedItems.length === 0}
              onClick={() => setSelection(new Map())}
            >
              清空选择
            </button>
            <button
              type="button"
              className="btn-primary px-3.5 py-1.5 text-xs"
              disabled={!selectedItems.length || submitting || selectedItems.some((item) => item.handler_available === false)}
              onClick={() => setReleaseSelection(selectedItems)}
            >
              批量放行 ({selectedItems.length})
            </button>
            <button
              type="button"
              className="btn-danger px-3.5 py-1.5 text-xs"
              disabled={selectedItems.length === 0 || submitting}
              onClick={() => setIgnoreSelection(selectedItems)}
            >
              忽略选中 ({selectedItems.length})
            </button>
          </div>
        </div>
      )}

      {queue && items.length === 0 ? (
        <div className="card space-y-2 text-center py-10">
          <p className="text-base font-medium text-foreground">当前没有待发送的消息</p>
          <p className="text-sm text-muted-foreground">
            {(pendingTotal ?? 0) > 0
              ? `当前筛选条件下无匹配结果（全部待处理共 ${pendingTotal} 条），可尝试重置筛选条件。`
              : '机器草离线积压或超时的历史消息会自动暂存在这里，等待你处理。'}
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {items.map((item) => {
            const selected = selection.get(item.id) === item.version
            const expanded = expandedIds.has(item.id)
            const mediaMeta = mediaStatusMeta(item.media_status)
            return (
              <article
                key={item.id}
                className={`card space-y-4 transition-colors ${
                  selected ? 'border-primary ring-2 ring-primary/25' : ''
                }`}
              >
                <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                  <div className="flex items-start gap-3 min-w-0">
                    <input
                      type="checkbox"
                      aria-label={`选择消息 ${item.source_name || item.source_key}`}
                      className="mt-1 size-4 shrink-0 rounded border-input accent-primary"
                      checked={selected}
                      onChange={() => setSelection((prev) => toggleSelectedItem(prev, item))}
                    />
                    <div className="min-w-0 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="badge-info">{platformLabel(item.platform)}</span>
                        <span className="badge-neutral">{eventTypeLabel(item.event_type)}</span>
                        <span className="badge-warning">{enqueueReasonLabel(item.enqueue_reason)}</span>
                        <span className={mediaMeta.className}>{mediaMeta.label}</span>
                        {!item.event_time_reliable && (
                          <span className="badge-danger">发布时间不可靠</span>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                        <span className="font-semibold text-foreground">
                          {item.source_name || item.source_key}
                        </span>
                        <span>ID: {item.source_key}</span>
                        <span>
                          原始时间：{item.event_time ? formatDateTime(item.event_time) : '未知（保守暂存）'}
                        </span>
                        {item.source_url && (
                          <a
                            href={item.source_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="font-medium text-primary hover:underline"
                          >
                            查看原文
                          </a>
                        )}
                      </div>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 shrink-0 pl-7 sm:pl-0">
                    <button
                      type="button"
                      className="btn-primary min-h-9 px-3 py-1.5 text-xs"
                      disabled={submitting || item.handler_available === false}
                      onClick={() => setReleaseSelection([item])}
                    >
                      放行
                    </button>
                    <button
                      type="button"
                      className="btn-secondary min-h-9 px-3 py-1.5 text-xs"
                      onClick={() => handleKeepItem(item)}
                    >
                      保留
                    </button>
                    <button
                      type="button"
                      className="btn-danger min-h-9 px-3 py-1.5 text-xs"
                      disabled={submitting}
                      onClick={() => setIgnoreSelection([item])}
                    >
                      忽略
                    </button>
                  </div>
                </div>

                {selection.get(item.id) === 'changed' && (
                  <p role="alert" className="ml-7 text-sm text-amber-700 dark:text-amber-300">
                    消息状态已变化，已取消勾选。请核对目标后重新勾选。
                  </p>
                )}

                {item.summary && (
                  <p className="pl-7 text-sm leading-6 text-foreground break-words whitespace-pre-wrap">
                    {item.summary}
                  </p>
                )}

                {item.handler_available === false && (
                  <p className="ml-7 text-sm text-amber-700 dark:text-amber-300">
                    来源处理器未就绪，暂不能放行。可继续保留或忽略。
                  </p>
                )}

                {item.media_note && (
                  <div className="ml-7 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-300">
                    媒体提示：{item.media_note}
                  </div>
                )}

                {item.status_reason && (
                  <div className="ml-7 rounded-xl border border-border bg-secondary/60 px-3 py-2 text-xs text-muted-foreground">
                    上次处理说明：{item.status_reason}
                  </div>
                )}

                <div className="ml-7 space-y-2 border-t border-border pt-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                    <span>
                      投递进度（只读）：已送达 {item.target_counts.sent} / {item.target_counts.total}
                      {(item.target_counts.sending ?? 0) > 0 && ` · 已放行未完成 ${item.target_counts.sending}`}
                      {(item.target_counts.uncertain ?? 0) > 0 && ` · 送达待核实 ${item.target_counts.uncertain}`}
                      {item.target_counts.pending > 0 ? ` · 待发 ${item.target_counts.pending}` : ''}
                      {item.target_counts.failed > 0 ? ` · 失败待续 ${item.target_counts.failed}` : ''}
                      {(item.target_counts.skipped ?? 0) > 0 && ` · 已跳过 ${item.target_counts.skipped}`}
                      {item.target_counts.unsubscribed > 0 && ` · 已取消订阅 ${item.target_counts.unsubscribed}`}
                      {item.target_counts.rejected > 0 ? ` · 平台拒绝 ${item.target_counts.rejected}` : ''}
                    </span>
                    <button
                      type="button"
                      className="font-medium text-primary hover:underline"
                      onClick={() => toggleExpand(item.id)}
                    >
                      {expanded ? '收起目标明细' : `查看 ${item.targets.length} 个目标明细`}
                    </button>
                  </div>

                  {expanded && (
                    <div className="space-y-2.5">
                      <div className="grid gap-2 sm:grid-cols-2">
                        {item.targets.map((target) => {
                          const tMeta = targetStatusMeta(target.status)
                          return (
                            <div
                              key={target.id}
                              className="flex flex-col gap-1 rounded-xl border border-border bg-background/60 px-3 py-2 text-xs"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-1.5">
                                <span className="font-mono text-foreground break-all">
                                  [{channelLabel(target.channel)}] {targetTypeLabel(target.target_type)} {target.target_id}
                                </span>
                                {target.channel_available === false && <span className="badge-warning">通道离线</span>}
                                <span className={tMeta.className}>{tMeta.label}</span>
                              </div>
                              <div className="flex flex-wrap gap-2 text-muted-foreground">
                                {target.total_parts ? (
                                  <span>
                                    分段进度：{target.part_progress} / {target.total_parts}
                                  </span>
                                ) : target.part_progress > 0 ? (
                                  <span>分段进度：{target.part_progress}</span>
                                ) : null}
                                {target.sent_at && <span>送达：{formatDateTime(target.sent_at)}</span>}
                              </div>
                              {target.last_error && (
                                <span className="text-red-600 dark:text-red-400 break-words">
                                  原因：{target.last_error}
                                </span>
                              )}
                            </div>
                          )
                        })}
                      </div>
                      <DeliveryHistory key={item.version} item={item} />
                    </div>
                  )}
                </div>
              </article>
            )
          })}
        </div>
      )}

      {queue && queue.total > 0 && (
        <Pagination
          page={page}
          pageSize={PAGE_SIZE}
          total={queue.total}
          onPageChange={(next) => {
            setSelection(new Map())
            setPage(next)
          }}
        />
      )}

      {releaseSelection && (
        <ReleaseDialog
          selection={releaseSelection}
          intervalSeconds={intervalSeconds}
          submitting={submitting}
          error={submitError}
          onCancel={() => {
            setReleaseSelection(null)
            setSubmitError('')
          }}
          onConfirm={confirmRelease}
        />
      )}

      <ConfirmDialog
        open={!!ignoreSelection?.length}
        title="确认忽略剩余待处理目标"
        message={
          <div className="space-y-2">
            <p>
              仅忽略所选 {ignoreSummary.itemCount} 条消息中尚未放行的目标，
              涉及 {ignoreSummary.uniqueTargetCount} 个群或好友，共 {ignoreSummary.recipients.length} 次待投递。
            </p>
            <p>已放行的目标会继续投递。如需停止人工补发，请使用「中止批次」。</p>
          </div>
        }
        confirmLabel="确认忽略"
        cancelLabel="取消"
        loading={submitting}
        error={submitError}
        onCancel={() => {
          setIgnoreSelection(null)
          setSubmitError('')
        }}
        onConfirm={() => void confirmIgnore()}
      />
    </div>
  )
}
