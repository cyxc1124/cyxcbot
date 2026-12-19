import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  getPushBatches,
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
import { useMountAsync } from '../../hooks/useMountAsync'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import {
  CATEGORY_OPTIONS,
  channelLabel,
  enqueueReasonLabel,
  eventTypeLabel,
  mediaStatusMeta,
  outcomeMeta,
  platformLabel,
  selectAllVisible,
  summarizeSelection,
  targetStatusMeta,
  targetTypeLabel,
  toggleSelectedId,
} from './pushHelpers'

const PAGE_SIZE = 20

function toIsoParam(localDatetime: string): string | undefined {
  if (!localDatetime.trim()) return undefined
  const date = new Date(localDatetime)
  if (Number.isNaN(date.getTime())) return undefined
  return date.toISOString()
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

  const [queue, setQueue] = useState<PushQueueListResponse | null>(null)
  const [summary, setSummary] = useState<PushSummary | null>(null)
  const [batches, setBatches] = useState<PushBatch[]>([])
  const [settings, setSettings] = useState<PushSettings | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)

  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set())
  const [expandedIds, setExpandedIds] = useState<Set<number>>(() => new Set())
  const [detailsById, setDetailsById] = useState<Record<number, PushQueueDetailResponse>>({})

  // 后台轮询可能改变分页，展示与提交都使用打开确认框时的选择和版本。
  const [releaseSelection, setReleaseSelection] = useState<PushQueueItem[] | null>(null)
  const [ignoreSelection, setIgnoreSelection] = useState<PushQueueItem[] | null>(null)
  const [submitting, setSubmitting] = useState(false)

  const requestIdRef = useRef(0)
  const mountedRef = useRef(true)
  const detailSeqRef = useRef<Record<number, number>>({})
  const expandedIdsRef = useRef<Set<number>>(new Set())
  const detailVersionRef = useRef<Record<number, number>>({})

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      requestIdRef.current += 1
    }
  }, [])

  const fetchItemDetail = useCallback((id: number) => {
    const seq = (detailSeqRef.current[id] ?? 0) + 1
    detailSeqRef.current[id] = seq
    void getPushQueueItem(id)
      .then((detail) => {
        if (!mountedRef.current || detailSeqRef.current[id] !== seq) return
        detailVersionRef.current[id] = detail.version
        setDetailsById((prev) => ({ ...prev, [id]: detail }))
      })
      .catch(() => {
        // Keep list snapshot visible if detail refresh fails transiently.
      })
  }, [])

  const loadQueue = useCallback(async () => {
    const reqId = ++requestIdRef.current
    try {
      const [queueRes, summaryRes, batchRes, settingsRes] = await Promise.all([
        getPushQueue({
          status: 'pending',
          category,
          q: appliedSearch || undefined,
          start_time: toIsoParam(appliedStartTime),
          end_time: toIsoParam(appliedEndTime),
          page,
          page_size: PAGE_SIZE,
        }),
        getPushSummary(),
        getPushBatches({ status: 'running', limit: 20 }),
        getPushSettings(),
      ])
      if (reqId !== requestIdRef.current) return
      const lastPage = Math.max(1, Math.ceil(queueRes.total / PAGE_SIZE))
      if (queueRes.items.length === 0 && page > lastPage) {
        setPage(lastPage)
        return
      }
      setQueue(queueRes)
      setSummary(summaryRes)
      setBatches(batchRes.items)
      setSettings(settingsRes)
      // 剔除已不在当前可见列表中的勾选项与缓存详情，避免误操作或展示过期记录。
      const visibleIds = new Set(queueRes.items.map((item) => item.id))
      setSelectedIds((prev) => {
        const next = new Set([...prev].filter((id) => visibleIds.has(id)))
        return next.size === prev.size ? prev : next
      })
      setDetailsById((prev) => {
        const keys = Object.keys(prev)
        if (keys.every((k) => visibleIds.has(Number(k)))) return prev
        const next: Record<number, PushQueueDetailResponse> = {}
        for (const k of keys) {
          const numId = Number(k)
          if (visibleIds.has(numId)) next[numId] = prev[numId]
          else delete detailVersionRef.current[numId]
        }
        return next
      })
      for (const item of queueRes.items) {
        if (
          expandedIdsRef.current.has(item.id) &&
          detailVersionRef.current[item.id] !== item.version
        ) {
          fetchItemDetail(item.id)
        }
      }
      setError('')
    } catch (err) {
      if (reqId !== requestIdRef.current) return
      setError(formatApiError(err, '加载待发送队列失败'))
    } finally {
      if (reqId === requestIdRef.current) {
        setLoading(false)
      }
    }
  }, [appliedEndTime, appliedSearch, appliedStartTime, category, fetchItemDetail, page])

  useMountAsync(loadQueue)

  // 有运行中批次时自动每 2 秒刷新进度，刷新页面后仍可持续查看。
  const hasRunningBatch = batches.some((b) => b.status === 'running')
  useEffect(() => {
    if (!hasRunningBatch) return
    const timer = setInterval(() => {
      void loadQueue()
    }, 2000)
    return () => clearInterval(timer)
  }, [hasRunningBatch, loadQueue])

  const items = useMemo(() => queue?.items ?? [], [queue?.items])

  const handleCategoryChange = (next: PushCategory) => {
    setCategory(next)
    setPage(1)
    setSelectedIds(new Set())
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
    setSelectedIds(new Set())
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
    setSelectedIds(new Set())
  }

  const toggleExpand = (id: number) => {
    const willExpand = !expandedIds.has(id)
    setExpandedIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      expandedIdsRef.current = next
      return next
    })
    if (willExpand) {
      fetchItemDetail(id)
    }
  }

  const releaseSummary = useMemo(() => {
    if (!releaseSelection) return { itemCount: 0, uniqueTargetCount: 0 }
    return summarizeSelection(releaseSelection)
  }, [releaseSelection])

  const confirmRelease = async () => {
    if (submitting || !releaseSelection?.length) return
    setSubmitting(true)
    try {
      const res = await releasePushItems(releaseSelection, false)
      setReleaseSelection(null)
      setSelectedIds(new Set())
      const conflicts = res.results.filter((r) => r.status !== 'accepted')
      if (res.accepted_ids.length > 0 && conflicts.length === 0) {
        showToast('success', `已提交放行 ${res.accepted_ids.length} 条消息（间隔 ${res.interval_seconds} 秒，关闭 @全体）`)
      } else if (res.accepted_ids.length > 0 && conflicts.length > 0) {
        showToast(
          'info',
          `已放行 ${res.accepted_ids.length} 条；${conflicts.length} 条未执行（${conflicts[0].message}）`,
        )
      } else {
        showToast('error', conflicts[0]?.message || '所选消息当前无法放行，请刷新后重试')
      }
      await loadQueue()
    } catch (err) {
      showToast('error', formatApiError(err, '提交放行失败'))
    } finally {
      setSubmitting(false)
    }
  }

  const confirmIgnore = async () => {
    if (submitting || !ignoreSelection?.length) return
    setSubmitting(true)
    try {
      const res = await ignorePushItems(ignoreSelection)
      setIgnoreSelection(null)
      setSelectedIds(new Set())
      const conflicts = res.results.filter((r) => r.status !== 'ignored')
      if (res.ignored_ids.length > 0 && conflicts.length === 0) {
        showToast('success', `已忽略 ${res.ignored_ids.length} 条消息，后续不会自动补发`)
      } else if (res.ignored_ids.length > 0) {
        showToast(
          'info',
          `已忽略 ${res.ignored_ids.length} 条；${conflicts.length} 条状态已变化（${conflicts[0].message}）`,
        )
      } else {
        showToast('error', conflicts[0]?.message || '所选消息已被其他管理员处理')
      }
      await loadQueue()
    } catch (err) {
      showToast('error', formatApiError(err, '忽略操作失败'))
    } finally {
      setSubmitting(false)
    }
  }

  const handleKeepItem = (item: PushQueueItem) => {
    setSelectedIds((prev) => {
      if (!prev.has(item.id)) return prev
      const next = new Set(prev)
      next.delete(item.id)
      return next
    })
    showToast('info', '该消息已继续保留在待发送队列中')
  }

  if (loading && !queue && !error) return <PageLoading />

  const offlineChannels = Object.values(summary?.channels ?? {}).filter((ch) => !ch.available)
  const pendingTotal = queue?.pending_total ?? summary?.pending_count ?? 0
  const allVisibleSelected = items.length > 0 && items.every((item) => selectedIds.has(item.id))
  const intervalSeconds = settings?.push_target_interval_seconds ?? 15

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-2xl font-bold text-foreground">待发送</h2>
            <span className={pendingTotal > 0 ? 'badge-warning' : 'badge-neutral'}>
              待处理 {pendingTotal} 条
            </span>
          </div>
          <p className="mt-1 text-sm text-muted-foreground">
            离线积压与超时的历史消息在此等待管理员决定。接收范围由原订阅关系确定且只读，已送达的目标和分段不会重发。
          </p>
        </div>
        <button type="button" className="btn-secondary" onClick={() => void loadQueue()}>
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

      <ActiveBatchBanner batches={batches} onUpdated={loadQueue} />

      {error && <LoadErrorBanner message={error} onRetry={() => void loadQueue()} />}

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

      {items.length > 0 && (
        <div className="card flex flex-wrap items-center justify-between gap-3 py-4">
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <label className="inline-flex cursor-pointer items-center gap-2 font-medium text-foreground">
              <input
                type="checkbox"
                className="size-4 rounded border-input accent-primary"
                checked={allVisibleSelected}
                onChange={(e) =>
                  setSelectedIds(e.target.checked ? selectAllVisible(items) : new Set())
                }
              />
              全选本页
            </label>
            <span className="text-muted-foreground">
              已选 <strong className="text-foreground">{selectedIds.size}</strong> 条，
              未选 <strong className="text-foreground">{Math.max(0, items.length - selectedIds.size)}</strong> 条
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="btn-ghost px-3 py-1.5 text-xs"
              disabled={selectedIds.size === 0}
              onClick={() => setSelectedIds(new Set())}
            >
              清空选择
            </button>
            <button
              type="button"
              className="btn-primary px-3.5 py-1.5 text-xs"
              disabled={selectedIds.size === 0 || submitting}
              onClick={() => setReleaseSelection(items.filter((item) => selectedIds.has(item.id)))}
            >
              批量放行 ({selectedIds.size})
            </button>
            <button
              type="button"
              className="btn-danger px-3.5 py-1.5 text-xs"
              disabled={selectedIds.size === 0 || submitting}
              onClick={() => setIgnoreSelection(items.filter((item) => selectedIds.has(item.id)))}
            >
              忽略选中 ({selectedIds.size})
            </button>
          </div>
        </div>
      )}

      {queue && items.length === 0 ? (
        <div className="card space-y-2 text-center py-10">
          <p className="text-base font-medium text-foreground">当前没有待发送的消息</p>
          <p className="text-sm text-muted-foreground">
            {pendingTotal > 0
              ? `当前筛选条件下无匹配结果（全部待处理共 ${pendingTotal} 条），可尝试重置筛选条件。`
              : '机器草离线积压或超时的历史消息会自动暂存在这里，等待你处理。'}
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {items.map((item) => {
            const selected = selectedIds.has(item.id)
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
                      onChange={() => setSelectedIds((prev) => toggleSelectedId(prev, item.id))}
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
                      disabled={submitting}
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

                {item.summary && (
                  <p className="pl-7 text-sm leading-6 text-foreground break-words whitespace-pre-wrap">
                    {item.summary}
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
                      {item.target_counts.pending > 0 ? ` · 待发 ${item.target_counts.pending}` : ''}
                      {item.target_counts.failed > 0 ? ` · 失败待续 ${item.target_counts.failed}` : ''}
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

                  {expanded && (() => {
                    const detail = detailsById[item.id]
                    const displayTargets = item.targets
                    const recentRecords = detail?.records ?? []
                    return (
                      <div className="space-y-2.5">
                        <div className="grid gap-2 sm:grid-cols-2">
                          {displayTargets.map((target) => {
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
                                  <span className={tMeta.className}>{tMeta.label}</span>
                                </div>
                                <div className="flex flex-wrap gap-2 text-muted-foreground">
                                  {target.total_parts ? (
                                    <span>
                                      分段进度：{target.part_progress} / {target.total_parts}
                                    </span>
                                  ) : target.part_progress > 0 ? (
                                    <span>已确认分段：{target.part_progress}</span>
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
                        {recentRecords.length > 0 && (
                          <div className="rounded-xl border border-border bg-background/40 px-3 py-2 text-xs space-y-1">
                            <div className="font-medium text-foreground">历史尝试记录</div>
                            {recentRecords.slice(0, 5).map((rec) => {
                              const oMeta = outcomeMeta(rec.outcome)
                              return (
                                <div key={rec.id} className="flex flex-wrap items-center gap-2 text-muted-foreground">
                                  <span className={oMeta.className}>{oMeta.label}</span>
                                  <span>{formatDateTime(rec.created_at)}</span>
                                  <span>操作人：{rec.actor || '系统'}</span>
                                  {rec.reason && <span className="break-words">· {rec.reason}</span>}
                                </div>
                              )
                            })}
                          </div>
                        )}
                      </div>
                    )
                  })()}
                </div>
              </article>
            )
          })}
        </div>
      )}

      {queue && queue.total > 0 && (
        <Pagination page={page} pageSize={PAGE_SIZE} total={queue.total} onPageChange={setPage} />
      )}

      <ConfirmDialog
        open={!!releaseSelection?.length}
        title="确认放行待发送消息"
        message={
          <div className="space-y-2">
            <p>
              即将按原始时间从早到晚补发 <strong className="text-foreground">{releaseSummary.itemCount}</strong> 条消息，
              涉及 <strong className="text-foreground">{releaseSummary.uniqueTargetCount}</strong> 个待投递目标。
            </p>
            <ul className="list-disc pl-5 space-y-1 text-xs">
              <li>同一目标跨插件发送间隔：{intervalSeconds} 秒</li>
              <li>@全体状态：关闭（历史补发默认不 @全体）</li>
              <li>接收范围只读，仅发给原计划中仍订阅且尚未送达的目标与分段</li>
            </ul>
          </div>
        }
        confirmLabel="确认放行"
        cancelLabel="取消"
        loading={submitting}
        onCancel={() => {
          if (!submitting) setReleaseSelection(null)
        }}
        onConfirm={() => void confirmRelease()}
      />

      <ConfirmDialog
        open={!!ignoreSelection?.length}
        title="确认忽略所选消息"
        message={`确定忽略这 ${ignoreSelection?.length ?? 0} 条消息？忽略后不会自动补发，也不会因后续轮询重新回到待发送列表。`}
        confirmLabel="确认忽略"
        cancelLabel="取消"
        loading={submitting}
        onCancel={() => {
          if (!submitting) setIgnoreSelection(null)
        }}
        onConfirm={() => void confirmIgnore()}
      />
    </div>
  )
}
