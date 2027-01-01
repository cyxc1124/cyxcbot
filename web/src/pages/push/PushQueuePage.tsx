import { PendingFilters } from './PendingFilters'
import { useListState, useListScroll } from '../../hooks/useListState'
import { useState, type FormEvent } from 'react'
import type { PushCategory, PushQueueItem, PushQueueListResponse } from '../../api/types'
import { Icon } from '../../components/Icon'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { Pagination } from '../../components/Pagination'
import { ValidatedForm, ValidatedInput } from '../../components/ValidatedForm'
import { useToast } from '../../contexts/ToastContext'
import { formatDateTime } from '../../utils/format'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import { DeliveryHistory } from './DeliveryHistory'
import { PushActionDialog } from './PushActionDialog'
import {
  CATEGORY_OPTIONS,
  channelLabel,
  enqueueReasonLabel,
  mediaStatusMeta,
  pushSourceLabel,
  type QueueSelection,
  reconcileSelection,
  removedSelectionCount,
  selectAllVisible,
  targetStatusMeta,
  targetTypeLabel,
  toggleSelectedItem,
} from './pushHelpers'
import { usePushAction } from './usePushAction'
import { useQueue } from './usePushQueries'

const PAGE_SIZE = 20

function toIsoParam(localDatetime: string): string | undefined {
  if (!localDatetime.trim()) return undefined
  const date = new Date(localDatetime)
  if (Number.isNaN(date.getTime())) return undefined
  return date.toISOString()
}

export function PushQueuePage() {
  const { showToast } = useToast()

  const [category, setCategory] = useListState<PushCategory>('queue:category', 'all')
  const [appliedSearch, setAppliedSearch] = useListState('queue:appliedSearch', '')
  const [searchInput, setSearchInput] = useState(appliedSearch)
  const [appliedStartTime, setAppliedStartTime] = useListState('queue:appliedStartTime', '')
  const [appliedEndTime, setAppliedEndTime] = useListState('queue:appliedEndTime', '')
  const [startTimeInput, setStartTimeInput] = useState(appliedStartTime)
  const [endTimeInput, setEndTimeInput] = useState(appliedEndTime)
  const filtersPending = searchInput.trim() !== appliedSearch ||
    startTimeInput !== appliedStartTime || endTimeInput !== appliedEndTime
  useListScroll('queue')
  const [page, setPage] = useListState('queue:page', 1)

  const [selection, replaceSelection] = useState<QueueSelection>(() => new Map())
  const [removedCount, setRemovedCount] = useState(0)
  const setSelection: typeof replaceSelection = (next) => {
    setRemovedCount(0)
    replaceSelection(next)
  }
  const [expandedIds, setExpandedIds] = useState<Set<number>>(() => new Set())

  const { queue, summary, pendingTotal, outdated, listFailed, settings, runningBatches, batchNotice, loading, error, refresh, finishWrite, release, ignore } =
    useQueue({
      status: 'pending',
      category,
      q: appliedSearch || undefined,
      start_time: toIsoParam(appliedStartTime),
      end_time: toIsoParam(appliedEndTime),
      page,
      page_size: PAGE_SIZE,
    })
  const action = usePushAction({ release, ignore, refresh }, () => setSelection(new Map()))
  const actionsDisabled = filtersPending || !!action.pending || listFailed || outdated
  const pendingIds = new Set(action.pending?.command.items.map(item => item.id))
  const [previous, setPrevious] = useState<PushQueueListResponse>()
  if (queue && queue !== previous) {
    setPrevious(queue)
    const last = Math.max(1, Math.ceil(queue.total / PAGE_SIZE))
    const next = reconcileSelection(selection, queue.items)
    const removed = removedSelectionCount(selection, next)
    if (removed) setRemovedCount(removedCount + removed)
    replaceSelection(next)
    if (page > last && !queue.items.length) setPage(last)
  }
  const items = queue?.items ?? []
  const filtered = category !== 'all' || !!(appliedSearch || appliedStartTime || appliedEndTime)
  const waitingForList = outdated || (listFailed && !items.length)
  const selectedItems = items.filter((item) => selection.get(item.id) === item.version)

  const handleCategoryChange = (next: PushCategory) => {
    setCategory(next)
    setPage(1)
    setSelection(new Map())
  }

  const handleApplyFilters = (event: FormEvent) => {
    event.preventDefault()
    const startIso = toIsoParam(startTimeInput)
    const endIso = toIsoParam(endTimeInput)
    if (startIso && endIso && startIso > endIso) {
      showToast('error', '开始时间不能晚于结束时间')
      return
    }
    setSearchInput(searchInput.trim())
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

  const handleKeepItem = (item: PushQueueItem) => {
    setSelection((prev) => {
      if (!prev.has(item.id)) return prev
      const next = new Map(prev)
      next.delete(item.id)
      return next
    })
    showToast('info', '「保留」只取消本页勾选，不会提交或撤销请求。')
  }

  const offlineChannels = Object.values(summary?.channels ?? {}).filter((ch) => !ch.available)
  const currentById = new Map(items.map(item => [item.id, item]))
  const selectionChanged = action.draft?.items.some(item => currentById.get(item.id)?.version !== item.version)
  const unavailable = action.draft && action.draft.kind !== 'ignore' && (
    !settings || action.draft.intervalSeconds !== (settings.release_interval_seconds ?? settings.push_target_interval_seconds) ||
    action.draft.items.some(chosen => {
      const current = currentById.get(chosen.id)
      if (!current) return false
      const online = new Map(current.targets.map(t => [t.id, t.channel_available]))
      return current.handler_available === false || !!current.release_blocked_reason ||
        chosen.targets.some(target => online.has(target.id) && online.get(target.id) !== target.channel_available)
    })
  )
  const allVisibleSelected = items.length > 0 && selectedItems.length === items.length
  const intervalSeconds = settings?.release_interval_seconds ?? settings?.push_target_interval_seconds ?? 15

  return (
    <div className="space-y-4">
      <div>
        <div className="flex items-center justify-between gap-2 sm:gap-3">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1">
            <h2 className="page-title shrink-0">待发送</h2>
            {pendingTotal != null && (
              <span className={`${pendingTotal > 0 ? 'badge-warning' : 'badge-neutral'} tabular-nums`}>
                待处理 {pendingTotal} 条
              </span>
            )}
          </div>
          <button
            type="button"
            className="btn-secondary btn-compact shrink-0"
            onClick={() => void refresh()}
          >
            <Icon name="refresh" className="size-3.5" />
            刷新列表
          </button>
        </div>
        <p className="page-subtitle">
          这里仅列出已接入统一队列的积压消息。接收范围由原订阅关系确定且只读，已确认送达的目标和分段不会重发。
        </p>
      </div>

      {offlineChannels.length > 0 && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-[11px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs leading-5 text-[var(--status-warning-fg)]"
        >
          <Icon name="warning" className="mt-0.5 size-4 shrink-0" />
          <span className="min-w-0 wrap-anywhere">
            当前离线通道：{offlineChannels.map((ch) => channelLabel(ch.channel)).join('、')}。
            发往离线通道的目标将无法立即送达，放行后未完成部分会留在待发送队列中。
          </span>
        </div>
      )}

      {removedCount > 0 && (
        <p
          role="status"
          className="rounded-[11px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs leading-5 text-[var(--status-warning-fg)] tabular-nums"
        >
          列表更新后，{removedCount} 条消息已不在当前页，已取消勾选。请核对剩余选择。
        </p>
      )}

      <PushActionDialog action={action} stale={outdated || listFailed || !!unavailable} selectionChanged={selectionChanged} />
      <ActiveBatchBanner batches={runningBatches} notice={batchNotice} onUpdated={finishWrite} />

      {listFailed && items.length > 0 && (
        <p
          role="status"
          className="rounded-[11px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs leading-5 text-[var(--status-warning-fg)]"
        >
          当前为上次读取的消息，刷新成功后才可处理。
        </p>
      )}
      {error && <LoadErrorBanner message={error} onRetry={() => void refresh()} />}

      <div className="card space-y-3 p-3 sm:p-4">
        <div className="flex flex-wrap items-center gap-1" role="tablist" aria-label="消息分类">
          {CATEGORY_OPTIONS.map((opt) => {
            const active = category === opt.value
            return (
              <button
                key={opt.value}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => handleCategoryChange(opt.value)}
                className={`inline-flex h-8 items-center rounded-[7px] px-2.5 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring ${
                  active
                    ? 'bg-primary text-primary-foreground'
                    : 'border border-border bg-background text-muted-foreground hover:bg-hover hover:text-foreground'
                }`}
              >
                {opt.label}
              </button>
            )
          })}
        </div>

        <ValidatedForm
          onSubmit={handleApplyFilters}
          onReset={handleResetFilters}
          className="grid grid-cols-2 gap-2.5 xl:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)_minmax(0,1fr)_auto]"
        >
          <div className="col-span-2 min-w-0 sm:col-span-1">
            <label htmlFor="push-search" className="mb-1 block text-xs font-medium text-muted-foreground">
              作者 / 房间 / 摘要
            </label>
            <div className="relative">
              <Icon name="search" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-icon-muted" />
              <input
                id="push-search"
                type="text"
                className="input min-h-9 py-1.5 pl-8 text-xs"
                placeholder="输入昵称、UID、房间号或正文"
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
              />
            </div>
          </div>
          <div className="min-w-0 max-[480px]:col-span-2 max-[480px]:flex max-[480px]:items-center max-[480px]:gap-3">
            <label htmlFor="push-start-time" className="mb-1 block shrink-0 text-xs font-medium text-muted-foreground max-[480px]:mb-0">
              开始时间
            </label>
            <div className="min-w-0 flex-1">
              <ValidatedInput
                id="push-start-time"
                type="datetime-local"
                className="input min-h-9 min-w-0 px-2 py-1.5 text-xs tabular-nums dark:scheme-dark sm:px-3"
                value={startTimeInput}
                onChange={(e) => setStartTimeInput(e.target.value)}
              />
            </div>
          </div>
          <div className="min-w-0 max-[480px]:col-span-2 max-[480px]:flex max-[480px]:items-center max-[480px]:gap-3">
            <label htmlFor="push-end-time" className="mb-1 block shrink-0 text-xs font-medium text-muted-foreground max-[480px]:mb-0">
              结束时间
            </label>
            <div className="min-w-0 flex-1">
              <ValidatedInput
                id="push-end-time"
                type="datetime-local"
                className="input min-h-9 min-w-0 px-2 py-1.5 text-xs tabular-nums dark:scheme-dark sm:px-3"
                value={endTimeInput}
                onChange={(e) => setEndTimeInput(e.target.value)}
              />
            </div>
          </div>
          <div className="col-span-2 flex items-end gap-2 sm:col-span-1">
            <button type="submit" className="btn-primary min-h-9 flex-1 px-4 py-1.5 text-xs lg:flex-none">
              筛选
            </button>
            <button type="reset" className="btn-secondary min-h-9 px-3 py-1.5 text-xs">
              重置
            </button>
          </div>
        </ValidatedForm>
      </div>

      {filtersPending && (
        <PendingFilters
          search={appliedSearch}
          start={appliedStartTime}
          end={appliedEndTime}
          onRestore={() => {
            setSearchInput(appliedSearch)
            setStartTimeInput(appliedStartTime)
            setEndTimeInput(appliedEndTime)
          }}
        />
      )}

      {loading && <PageLoading />}

      {!waitingForList && items.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-[12px] border border-border bg-surface-subtle px-3 py-2.5 sm:px-4">
          <div className="flex flex-wrap items-center gap-3 text-xs sm:text-sm">
            <label className="inline-flex cursor-pointer items-center gap-2 font-medium text-foreground">
              <input
                type="checkbox"
                disabled={filtersPending}
                className="size-4 rounded border-input accent-primary"
                checked={allVisibleSelected}
                onChange={(e) =>
                  setSelection(e.target.checked ? selectAllVisible(items) : new Map())
                }
              />
              全选本页
            </label>
            <span className="text-muted-foreground tabular-nums">
              已选 <strong className="font-semibold text-foreground">{selectedItems.length}</strong> 条，
              未选 <strong className="font-semibold text-foreground">{Math.max(0, items.length - selectedItems.length)}</strong> 条
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              className="btn-ghost btn-compact"
              disabled={selectedItems.length === 0}
              onClick={() => setSelection(new Map())}
            >
              清空选择
            </button>
            <button
              type="button"
              className="btn-primary btn-compact"
              disabled={!settings || !selectedItems.length || actionsDisabled || selectedItems.some((item) => item.handler_available === false || !!item.release_blocked_reason)}
              onClick={() => action.open('release', selectedItems, intervalSeconds)}
            >
              批量放行 ({selectedItems.length})
            </button>
            <button
              type="button"
              className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
              disabled={selectedItems.length === 0 || actionsDisabled}
              onClick={() => action.open('ignore', selectedItems)}
            >
              忽略选中 ({selectedItems.length})
            </button>
          </div>
        </div>
      )}

      {waitingForList ? (
        <p role="status" className="card py-10 text-center text-sm text-muted-foreground">
          {listFailed ? '列表读取失败，请刷新后核对待处理消息。' : '待处理数量或通道状态已变化，正在更新列表…'}
        </p>
      ) : queue && items.length === 0 ? (
        <div className="card space-y-2 py-12 text-center">
          <p className="text-sm font-medium text-foreground">
            {filtered && (pendingTotal ?? 0) > 0 ? '当前筛选条件下没有待发送的消息' : '当前没有待发送的消息'}
          </p>
          <p className="text-xs leading-5 text-muted-foreground">
            {filtered && (pendingTotal ?? 0) > 0
              ? `当前筛选条件下无匹配结果（全部待处理共 ${pendingTotal} 条），可尝试重置筛选条件。`
              : '机器草接入统一队列后，离线积压或超时的消息会在这里等待你处理。'}
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {items.map((item) => {
            const selected = selection.get(item.id) === item.version
            const pending = pendingIds.has(item.id)
            const expanded = expandedIds.has(item.id)
            const mediaMeta = mediaStatusMeta(item.media_status)
            return (
              <article
                key={item.id}
                className={`card space-y-3 p-4 transition-colors ${
                  selected ? 'border-foreground/50 bg-surface-subtle/40 ring-1 ring-foreground/15' : ''
                }`}
              >
                <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                  <div className="flex min-w-0 items-start gap-3">
                    <input
                      type="checkbox"
                      disabled={filtersPending}
                      aria-label={`选择消息 ${item.source_name || item.source_key}`}
                      className="mt-1 size-4 shrink-0 rounded border-input accent-primary"
                      checked={selected}
                      onChange={() => setSelection((prev) => toggleSelectedItem(prev, item))}
                    />
                    <div className="min-w-0 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="badge-neutral max-w-full whitespace-normal wrap-anywhere">
                          {pushSourceLabel(item.platform, item.event_type)}
                        </span>
                        <span className="badge-warning max-w-full whitespace-normal wrap-anywhere">
                          {enqueueReasonLabel(item.enqueue_reason, item.status_reason)}
                        </span>
                        <span className={mediaMeta.className}>{mediaMeta.label}</span>
                        {!item.event_time_reliable && (
                          <span className="badge-warning">发布时间不可靠</span>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground tabular-nums">
                        <span className="text-sm font-semibold text-foreground wrap-anywhere">
                          {item.source_name || item.source_key}
                        </span>
                        <span className="font-mono break-all">消息 #{item.id}</span>
                        <span className="font-mono break-all">来源 ID {item.source_key}</span>
                        {item.event_type === 'pinned' && <span>发现置顶变更：{formatDateTime(item.observed_at)}</span>}
                        {item.event_type === 'live_start' || item.event_type === 'live_end' ? (
                          <>
                            <span className="font-mono break-all">场次 {item.event_id}</span>
                            <span>{item.event_type === 'live_start' ? '开播时间' : '发现下播'} {formatDateTime(item.event_time || item.observed_at)}</span>
                          </>
                        ) : (
                          <span>
                            {item.event_type === 'pinned' ? '原帖发布' : '原始时间'}：{item.event_time ? formatDateTime(item.event_time) : '未知（保守暂存）'}
                          </span>
                        )}
                        {item.source_url && (
                          <a
                            href={item.source_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="link-inline"
                          >
                            查看原文
                          </a>
                        )}
                      </div>
                    </div>
                  </div>

                  <div className="flex shrink-0 flex-wrap items-center gap-1.5 pl-7 sm:pl-0">
                    <button
                      type="button"
                      className="btn-primary btn-compact"
                      disabled={!settings || actionsDisabled || item.handler_available === false || !!item.release_blocked_reason}
                      onClick={() => action.open('release', [item], intervalSeconds)}
                    >
                      放行
                    </button>
                    <button
                      type="button"
                      className="btn-secondary btn-compact"
                      disabled={pending}
                      onClick={() => handleKeepItem(item)}
                    >
                      保留
                    </button>
                    <button
                      type="button"
                      className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
                      disabled={actionsDisabled}
                      onClick={() => action.open('ignore', [item])}
                    >
                      忽略
                    </button>
                  </div>
                </div>

                {selection.get(item.id) === 'changed' && (
                  <p
                    role="alert"
                    className="rounded-[9px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)] sm:ml-7"
                  >
                    消息状态已变化，已取消勾选。请核对目标后重新勾选。
                  </p>
                )}

                {item.summary && (
                  <p className="text-sm leading-6 text-body wrap-anywhere whitespace-pre-wrap sm:pl-7">
                    {item.summary}
                  </p>
                )}

                {item.event_type === 'tweet' && item.tweet_text && (
                  <details className="text-xs sm:ml-7">
                    <summary className="link-inline cursor-pointer">查看已保存的推文</summary>
                    <p className="mt-2 max-h-64 overflow-y-auto rounded-[10px] border border-border bg-surface-subtle p-3 text-sm leading-6 text-body whitespace-pre-wrap wrap-anywhere">
                      {item.tweet_text}
                    </p>
                  </details>
                )}

                {pending ? (
                  <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)] sm:ml-7">
                    这条消息的{action.pending?.command.kind === 'ignore' ? '忽略' : '放行'}结果尚未确认。更改勾选不会撤销请求。
                  </p>
                ) : item.handler_available === false && (
                  <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)] sm:ml-7">
                    来源处理器未就绪，暂不能放行。可继续保留或忽略。
                  </p>
                )}

                {item.release_blocked_reason && item.release_blocked_reason !== item.media_note && (
                  <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)] wrap-anywhere sm:ml-7">
                    {item.release_blocked_reason}
                  </p>
                )}
                {item.media_note && (
                  <div className="rounded-[9px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)] wrap-anywhere sm:ml-7">
                    媒体提示：{item.media_note}
                  </div>
                )}

                {item.status_reason && (
                  <div className="rounded-[9px] border border-border bg-surface-subtle px-3 py-2 text-xs leading-5 text-muted-foreground wrap-anywhere sm:ml-7">
                    上次处理说明：{item.status_reason}
                  </div>
                )}

                <div className="space-y-2.5 border-t border-border pt-2.5 sm:ml-7">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground tabular-nums">
                    <span className="wrap-anywhere">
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
                      className="link-inline inline-flex shrink-0 items-center gap-1"
                      aria-expanded={expanded}
                      onClick={() => toggleExpand(item.id)}
                    >
                      <span>{expanded ? '收起目标明细' : `查看 ${item.targets.length} 个目标明细`}</span>
                      <Icon
                        name="chevron-down"
                        className={`size-3.5 transition-transform duration-150 ${expanded ? 'rotate-180' : ''}`}
                      />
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
                              className="record-card flex flex-col gap-1 px-3 py-2.5 text-xs"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-1.5">
                                <span className="font-mono text-foreground break-all">
                                  [{channelLabel(target.channel)}] {targetTypeLabel(target.target_type)} {target.target_id}
                                </span>
                                <div className="flex flex-wrap items-center gap-1">
                                  {target.channel_available === false && <span className="badge-warning">通道离线</span>}
                                  <span className={tMeta.className}>{tMeta.label}</span>
                                </div>
                              </div>
                              <div className="flex flex-wrap gap-2 text-muted-foreground tabular-nums">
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
                                <span className="text-[var(--status-danger-fg)] wrap-anywhere">
                                  原因：{target.last_error}
                                </span>
                              )}
                            </div>
                          )
                        })}
                      </div>
                      <DeliveryHistory item={item} />
                    </div>
                  )}
                </div>
              </article>
            )
          })}
        </div>
      )}

      {!waitingForList && queue && queue.total > 0 && (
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
    </div>
  )
}
