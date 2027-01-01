import { PendingFilters } from './PendingFilters'
import { useListState, useListScroll } from '../../hooks/useListState'
import { useCallback, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { getPushQueueItem } from '../../api/client'
import type { PushCategory, PushRecordListResponse, PushSettings } from '../../api/types'
import { Icon } from '../../components/Icon'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { Pagination } from '../../components/Pagination'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { formatDateTime } from '../../utils/format'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import { PushActionDialog } from './PushActionDialog'
import {
  CATEGORY_OPTIONS,
  batchStatusMeta,
  channelLabel,
  isRecordExpired,
  outcomeMeta,
  pushSourceLabel,
  targetStatusMeta,
  targetTypeLabel,
} from './pushHelpers'
import { keys } from './queries'
import { usePushAction } from './usePushAction'
import { useRecords } from './usePushQueries'

const PAGE_SIZE = 20

// 只对照当前消息的记录，其他消息的轮询变化不应打断详情读取。
function recordHistory(data: PushRecordListResponse | undefined, itemId: number) {
  return data?.items.filter(row => row.queue_item_id === itemId)
    .map(row => [row.id, row.can_re_release, row.queue_item_status, row.queue_item_version, row.outcome].join(':')).join(',')
}

export function PushRecordsPage() {
  const { showToast } = useToast()

  const [triggerMode, setTriggerMode] = useListState('records:triggerMode', '')
  const [outcome, setOutcome] = useListState('records:outcome', '')
  const [category, setCategory] = useListState<PushCategory>('records:category', 'all')
  const [appliedSearch, setAppliedSearch] = useListState('records:appliedSearch', '')
  const [searchInput, setSearchInput] = useState(appliedSearch)
  const filtersPending = searchInput.trim() !== appliedSearch
  useListScroll('records')
  const [page, setPage] = useListState('records:page', 1)

  const [loadingRecordId, setLoadingRecordId] = useState<number | null>(null)

  const client = useQueryClient()
  const params = {
    trigger_mode: triggerMode || undefined,
    outcome: outcome || undefined,
    category,
    q: appliedSearch || undefined,
    page,
    page_size: PAGE_SIZE,
  }
  const { data, batches, settings, listFailed, runningBatches, batchNotice, loading, error, refresh, finishWrite, release, ignore } =
    useRecords(params)
  const action = usePushAction({ release, ignore, refresh })
  if (data && !data.items.length && page > Math.max(1, Math.ceil(data.total / PAGE_SIZE))) {
    setPage(Math.max(1, Math.ceil(data.total / PAGE_SIZE)))
  }
  const detailRequest = useRef<{ controller: AbortController; current: () => boolean } | null>(null)
  const cancelDetail = useCallback(() => {
    detailRequest.current?.controller.abort()
    detailRequest.current = null
    setLoadingRecordId(null)
  }, [])
  useLayoutEffect(() => cancelDetail, [triggerMode, outcome, category, appliedSearch, filtersPending, page, cancelDetail])
  useLayoutEffect(() => {
    if (detailRequest.current && !detailRequest.current.current()) cancelDetail()
  }, [data, cancelDetail])

  const refreshRecords = () => {
    cancelDetail()
    void refresh()
  }

  const handleSearch = (event: FormEvent) => {
    event.preventDefault()
    cancelDetail()
    setSearchInput(searchInput.trim())
    setAppliedSearch(searchInput.trim())
    setPage(1)
  }

  const openReRelease = async (recordId: number, id: number | null) => {
    if (!id || action.pending || filtersPending) return
    cancelDetail()
    const history = recordHistory(data, id)
    const listedVersion = data?.items.find(row => row.id === recordId)?.queue_item_version
    const request = {
      controller: new AbortController(),
      current: () => recordHistory(client.getQueryData<PushRecordListResponse>([...keys.records, params]), id) === history,
    }
    detailRequest.current = request
    setLoadingRecordId(recordId)
    try {
      const item = await getPushQueueItem(id, request.controller.signal)
      if (request.controller.signal.aborted || !request.current()) return
      if (listedVersion != null && item.version !== listedVersion) {
        showToast('error', '待发送消息已更新，请刷新后重新核对')
        refreshRecords()
        return
      }
      if (item.release_blocked_reason) {
        showToast('error', item.release_blocked_reason)
        refreshRecords()
        return
      }
      if (item.status !== 'pending' || item.handler_available === false) {
        showToast('error', item.handler_available === false
          ? '来源处理器未就绪，暂不能再次放行'
          : '消息状态已变化，请刷新后重新确认')
        void refresh()
        return
      }
      const policy = client.getQueryData<PushSettings>(keys.settings)
      if (!policy) {
        showToast('error', '推送设置尚未读到，请刷新后重试')
        return
      }
      action.open('retry', [item], policy.release_interval_seconds ?? policy.push_target_interval_seconds)
    } catch (err) {
      if (!request.controller.signal.aborted) showToast('error', formatApiError(err, '读取待发送消息失败'))
    } finally {
      if (detailRequest.current === request) {
        detailRequest.current = null
        setLoadingRecordId(null)
      }
    }
  }

  const records = data?.items ?? []

  return (
    <div className="space-y-4">
      <div>
        <div className="flex items-center justify-between gap-2 sm:gap-3">
          <h2 className="page-title shrink-0">发送记录</h2>
          <button type="button" className="btn-secondary btn-compact shrink-0" onClick={refreshRecords}>
            <Icon name="refresh" className="size-3.5" />
            刷新记录
          </button>
        </div>
        <p className="page-subtitle">
          区分自动推送与人工补发，追踪每条消息的送达、部分完成、失败、中止、忽略及失效原因。
        </p>
      </div>

      <PushActionDialog action={action} stale={listFailed || !settings ||
        (action.draft != null && action.draft.intervalSeconds !== (settings.release_interval_seconds ?? settings.push_target_interval_seconds))} />
      <ActiveBatchBanner
        notice={batchNotice}
        batches={runningBatches}
        onUpdating={cancelDetail}
        onUpdated={finishWrite}
      />

      {batches.length > 0 && (
        <section className="space-y-2.5">
          <div className="flex items-center gap-2">
            <h3 className="section-title">最近人工补发批次</h3>
            <span className="count-chip">{Math.min(batches.length, 6)}</span>
          </div>
          <div className="grid gap-2 sm:grid-cols-[repeat(auto-fit,minmax(min(100%,240px),1fr))] xl:grid-cols-[repeat(auto-fit,minmax(min(100%,300px),1fr))]">
            {batches.slice(0, 6).map((batch) => {
              const meta = batchStatusMeta(batch.status, batch.execution_phase)
              return (
                <div
                  key={batch.id}
                  className="record-card space-y-1.5 px-3.5 py-3 text-xs tabular-nums"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-foreground">批次 #{batch.id}</span>
                    <span className={meta.className}>{meta.label}</span>
                  </div>
                  <p className="text-muted-foreground">
                    共 {batch.total_items} 条 · 完成 {batch.completed_items} · 失败/待续 {batch.failed_items} · 中止 {batch.aborted_items}
                  </p>
                  <p className="text-muted-foreground wrap-anywhere">
                    {formatDateTime(batch.created_at)} · {batch.created_by || '管理员'}
                  </p>
                  {batch.error && (
                    <p className="text-[var(--status-warning-fg)] wrap-anywhere">{batch.error}</p>
                  )}
                </div>
              )
            })}
          </div>
        </section>
      )}

      {error && <LoadErrorBanner message={error} onRetry={refreshRecords} />}

      <form
        onSubmit={handleSearch}
        className="card grid grid-cols-2 gap-2.5 p-3 sm:grid-cols-3 sm:p-4 lg:grid-cols-[repeat(3,minmax(0,1fr))_minmax(0,1.25fr)_auto]"
      >
        <div className="min-w-0">
          <label htmlFor="rec-trigger" className="mb-1 block text-xs font-medium text-muted-foreground">
            触发方式
          </label>
          <select
            id="rec-trigger"
            className="input min-h-9 px-2 py-1.5 text-xs dark:scheme-dark sm:px-3"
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

        <div className="min-w-0">
          <label htmlFor="rec-outcome" className="mb-1 block text-xs font-medium text-muted-foreground">
            处理结果
          </label>
          <select
            id="rec-outcome"
            className="input min-h-9 px-2 py-1.5 text-xs dark:scheme-dark sm:px-3"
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

        <div className="min-w-0">
          <label htmlFor="rec-category" className="mb-1 block text-xs font-medium text-muted-foreground">
            分类
          </label>
          <select
            id="rec-category"
            className="input min-h-9 px-2 py-1.5 text-xs dark:scheme-dark sm:px-3"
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

        <div className="min-w-0 sm:col-span-2 lg:col-span-1">
          <label htmlFor="rec-search" className="mb-1 block text-xs font-medium text-muted-foreground">
            作者 / 房间 / 摘要
          </label>
          <div className="relative">
            <Icon name="search" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-icon-muted" />
            <input
              id="rec-search"
              type="text"
              className="input min-h-9 py-1.5 pl-8 text-xs"
              placeholder="关键词筛选"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
            />
          </div>
        </div>

        <div className="col-span-2 flex items-end sm:col-span-1">
          <button type="submit" className="btn-primary min-h-9 w-full px-4 py-1.5 text-xs lg:w-auto">
            筛选
          </button>
        </div>
      </form>

      {filtersPending && (
        <PendingFilters search={appliedSearch} onRestore={() => setSearchInput(appliedSearch)} />
      )}

      {loading && <PageLoading />}

      {data && !listFailed && records.length === 0 ? (
        <div className="card py-12 text-center text-sm text-muted-foreground">
          暂无匹配的发送记录。
        </div>
      ) : (
        <div className="space-y-3">
          {records.map((rec) => {
            const outMeta = outcomeMeta(rec.outcome, rec.action, rec.targets_incomplete)
            const ignored = rec.action === 'ignore'
            const isExpired = !ignored && isRecordExpired(rec.outcome, rec.queue_item_status)
            return (
              <article key={rec.id} className="card space-y-3 p-4">
                <div className="flex flex-col gap-2.5 sm:flex-row sm:items-start sm:justify-between">
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className={rec.trigger_mode === 'manual' ? 'badge-info' : 'badge-neutral'}>
                        {rec.trigger_mode === 'manual' ? '人工处理' : '自动推送'}
                      </span>
                      <span className={outMeta.className}>{outMeta.label}</span>
                      <span className="badge-neutral max-w-full whitespace-normal wrap-anywhere">
                        {pushSourceLabel(rec.platform, rec.event_type)}
                      </span>
                      {rec.queue_item_id != null && (
                        <span className="font-mono text-xs text-muted-foreground tabular-nums">
                          消息 #{rec.queue_item_id}
                        </span>
                      )}
                      {rec.batch_id && (
                        <span className="font-mono text-xs text-muted-foreground tabular-nums">
                          批次 #{rec.batch_id}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground tabular-nums">
                      <span className="text-sm font-semibold text-foreground wrap-anywhere">
                        {rec.source_name || rec.source_key}
                      </span>
                      <span>时间：{formatDateTime(rec.created_at)}</span>
                      <span className="wrap-anywhere">操作者：{rec.actor || 'system'}</span>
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
                          className="link-inline"
                        >
                          查看原文
                        </a>
                      )}
                    </div>
                  </div>

                  <div className="min-w-0 empty:hidden sm:max-w-[40%]">
                    {rec.can_re_release && !isExpired ? (
                      <button
                        type="button"
                        className="btn-primary btn-compact"
                        disabled={filtersPending || listFailed || !settings || !!action.pending || loadingRecordId === rec.id}
                        aria-busy={loadingRecordId === rec.id}
                        onClick={() => void openReRelease(rec.id, rec.queue_item_id)}
                      >
                        {loadingRecordId === rec.id ? '读取中…' : '再次放行'}
                      </button>
                    ) : rec.re_release_blocked_reason ? (
                      <span className="badge-neutral max-w-full whitespace-normal wrap-anywhere">
                        {rec.re_release_blocked_reason}
                      </span>
                    ) : isExpired ? (
                      <span className="badge-neutral">已失效，不可放行</span>
                    ) : null}
                  </div>
                </div>

                {rec.targets_incomplete && (
                  <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)]">
                    部分目标明细缺失或无法解析。统计保留原值，请先核实实际送达情况。
                  </p>
                )}
                {rec.summary && (
                  <p className="text-sm leading-6 text-body wrap-anywhere whitespace-pre-wrap">{rec.summary}</p>
                )}

                {rec.reason && (
                  <p className="rounded-[9px] border border-border bg-surface-subtle px-3 py-2 text-xs leading-5 text-muted-foreground wrap-anywhere">
                    原因：{rec.reason}
                  </p>
                )}

                {rec.targets.length > 0 && (
                  <div className="flex flex-wrap gap-2 border-t border-border/70 pt-2.5">
                    {rec.targets.map((target, index) => {
                      const tMeta = targetStatusMeta(target.status)
                      return (
                        <span
                          key={`${target.target_type}-${target.target_id}-${index}`}
                          className="inline-flex max-w-full flex-wrap items-center gap-1.5 rounded-[8px] border border-border bg-surface-subtle px-2.5 py-1 text-xs"
                        >
                          <span className="font-mono text-foreground break-all">
                            [{channelLabel(target.channel)}] {targetTypeLabel(target.target_type)} {target.target_id}
                          </span>
                          <span className={tMeta.className}>{ignored && '忽略前'}{tMeta.label}</span>
                          {(target.total_parts || target.part_progress > 0) && (
                            <span className="text-muted-foreground tabular-nums">
                              分段进度：{target.part_progress}{target.total_parts ? ` / ${target.total_parts}` : ''}
                            </span>
                          )}
                          {target.error && (
                            <span className="text-[var(--status-danger-fg)] wrap-anywhere">({target.error})</span>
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
    </div>
  )
}
