import { useListState, useListScroll } from '../hooks/useListState'
import { useMemo } from 'react'
import { Link } from 'react-router-dom'
import type { MonitorPollSchedule, XTarget } from '../api/types'
import { useTargetMappings } from '../hooks/useTargetMappings'
import { useConfirmDiscard } from '../hooks/useConfirmDiscard'
import { UnsavedChanges } from './UnsavedChanges'
import { formatDateTime } from '../utils/format'
import { ConfirmDialog } from './ConfirmDialog'
import { Icon } from './Icon'
import { LoadErrorBanner } from './LoadErrorBanner'
import { MonitorPollScheduleCard } from './MonitorPollScheduleCard'
import { TargetDetail } from './TargetDetail'
import { TargetForm } from './TargetForm'
import {
  getTargetDisplayName,
  getTargetId,
  type SubscriptionTarget,
  type TargetType,
} from './targetMapping/types'

interface TargetMappingSectionProps {
  type: TargetType
  title: string
  description: string
  pollSchedule: MonitorPollSchedule | null
  checking: boolean
  onCheck: () => void
  onTargetsChanged?: (completed: string) => Promise<boolean>
  statusError?: string
  retryStatus?: () => void
}

type StatusFilter = 'all' | 'enabled' | 'disabled'

function deleteImpact(target: SubscriptionTarget) {
  const recipients = [
    target.group_ids.length && `${target.group_ids.length} 个群`,
    target.user_ids.length && `${target.user_ids.length} 个好友`,
  ].filter(Boolean).join('和 ')
  return recipients
    ? `删除后将停止向 ${recipients}推送。此操作无法撤销。`
    : '删除后将移除此订阅的推送设置。此操作无法撤销。'
}

export function TargetMappingSection({
  type,
  title,
  description,
  pollSchedule,
  checking,
  onCheck,
  onTargetsChanged,
  statusError,
  retryStatus,
}: TargetMappingSectionProps) {
  const {
    groups,
    friends,
    targets,
    loading,
    error,
    retryLoad,
    selectedId,
    selectedTarget,
    showForm,
    dirty,
    saveError,
    discard,
    conflict,
    keepDraft,
    reviewConflict,
    reloadEdit,
    editingId,
    form,
    setForm,
    editOriginalId,
    saving,
    pendingWrites,
    idLabel,
    targetLabel,
    nameSource,
    openCreate,
    openEdit,
    selectTarget,
    clearSelection,
    resetForm,
    handleSubmit,
    pendingDelete,
    requestDelete,
    cancelDelete,
    handleDelete,
    toggleEnabled,
    toggleAtAll,
    refreshProfile,
  } = useTargetMappings({ type, onTargetsChanged })

  const [statusFilter, setStatusFilter] = useListState<StatusFilter>(`targets:${type}:statusFilter`, 'all')
  const [query, setQuery] = useListState(`targets:${type}:query`, '')
  const confirmDiscard = useConfirmDiscard()
  const leaveForm = (action: () => void, operation: string) => confirmDiscard({
    action, message: `${operation}将丢失当前订阅尚未保存的修改。`,
  })

  const enabledCount = useMemo(() => targets.filter((item) => item.enabled).length, [targets])
  const disabledCount = targets.length - enabledCount
  const destinationCount = useMemo(
    () => targets.reduce((sum, item) => sum + item.group_ids.length + item.user_ids.length, 0),
    [targets],
  )

  const filteredTargets = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    return targets.filter((target) => {
      if (statusFilter === 'enabled' && !target.enabled) return false
      if (statusFilter === 'disabled' && target.enabled) return false
      if (!keyword) return true
      const id = getTargetId(target, type).toLowerCase()
      const name = getTargetDisplayName(target, type, targetLabel).toLowerCase()
      return id.includes(keyword) || name.includes(keyword)
    })
  }, [query, statusFilter, targetLabel, targets, type])

  const showSplit = selectedId !== null || showForm
  useListScroll(`targets:${type}`, !showSplit)
  const listHiddenOnMobile = showSplit
  const settingsPath = type === 'x' ? '/x/settings' : '/bilibili/settings'

  const resetFilters = () => {
    setQuery('')
    setStatusFilter('all')
  }

  const renderListDeleteButton = (target: SubscriptionTarget) => {
    if (showSplit) return null
    return (
      <button
        type="button"
        className="btn-ghost btn-compact shrink-0 text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
        aria-label={`删除订阅，${idLabel} ${getTargetId(target, type)}`}
        aria-haspopup="dialog"
        disabled={pendingWrites.has(target.id)}
        onClick={() => requestDelete(target)}
      >
        删除
      </button>
    )
  }

  const renderCompactListItems = (items: SubscriptionTarget[]) => (
    <ul className="flex-1 divide-y divide-border/70 overflow-y-auto p-1.5">
      {items.map((target) => {
        const targetId = getTargetId(target, type)
        const displayName = getTargetDisplayName(target, type, targetLabel)
        const isSelected = selectedId === target.id
        return (
          <li key={target.id} className="flex items-center gap-1 py-0.5 first:pt-0 last:pb-0">
            <button
              type="button"
              disabled={saving}
              onClick={() => leaveForm(() => selectTarget(target), '切换订阅')}
              className={`min-w-0 flex-1 rounded-[9px] px-3 py-2.5 text-left transition-colors duration-150 ${
                isSelected ? 'bg-sidebar-accent text-foreground' : 'hover:bg-hover'
              }`}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium text-foreground">{displayName}</p>
                  <p className="mt-0.5 truncate font-mono text-xs text-muted-foreground">{targetId}</p>
                </div>
                <span
                  className={target.enabled ? 'badge-success text-[11px]' : 'badge-neutral text-[11px]'}
                >
                  <span
                    aria-hidden="true"
                    className={`size-1.5 rounded-full ${target.enabled ? 'bg-[var(--status-success-fg)]' : 'bg-icon-muted'}`}
                  />
                  {target.enabled ? '已启用' : '已禁用'}
                </span>
              </div>
              <div className="mt-1.5 flex items-center justify-between gap-2 text-xs text-muted-foreground tabular-nums">
                <span>
                  {target.group_ids.length} 个群 · {target.user_ids.length} 个好友
                </span>
                {target.at_all && <span className="text-[11px] text-body">@全体</span>}
              </div>
            </button>
            {renderListDeleteButton(target)}
          </li>
        )
      })}
    </ul>
  )

  const schedulePlaceholder = statusError ? '调度状态暂不可用' : '等待读取调度状态'
  const subscriptionStatus = (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs">
      {pollSchedule ? (
        <details className="min-w-0 flex-1 text-muted-foreground">
          <summary className="cursor-pointer list-none font-medium text-body hover:text-foreground [&::-webkit-details-marker]:hidden">
            <span className="inline-flex items-center gap-1.5">
              <Icon name="clock" className="size-3.5 text-icon-muted" />
              {pollSchedule.target_count} 个启用目标 · {pollSchedule.strategy === 'websocket_primary'
                ? 'WebSocket 实时检测'
                : `约每 ${Math.round(pollSchedule.per_target_cycle_seconds)} 秒轮询`}
            </span>
          </summary>
          <div className="mt-3">
            <MonitorPollScheduleCard title="当前 API 请求频率" schedule={pollSchedule} />
          </div>
        </details>
      ) : <span className="text-muted-foreground">{schedulePlaceholder}</span>}
      <Link to={settingsPath} className="link-inline shrink-0 text-xs">
        订阅参数
      </Link>
    </div>
  )

  const countLabel =
    filteredTargets.length === targets.length
      ? `${targets.length}`
      : `${filteredTargets.length} / ${targets.length}`

  return (
    <div className="space-y-4">
      <UnsavedChanges when={dirty} />
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="page-title">{title}</h2>
          <p className="page-subtitle">{description}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="btn-secondary"
            disabled={checking}
            onClick={onCheck}
          >
            <Icon name="refresh" className={`size-4 ${checking ? 'animate-spin' : ''}`} />
            {checking ? '检查中…' : '立即检查'}
          </button>
          <button type="button" className="btn-primary" disabled={saving} onClick={() => leaveForm(openCreate, '新建订阅')}>
            <Icon name="plus" className="size-4" />
            添加订阅
          </button>
        </div>
      </div>

      {error && <LoadErrorBanner message={error} onRetry={loading ? undefined : retryLoad} />}
      {statusError && <LoadErrorBanner message={statusError} onRetry={retryStatus} />}

      {targets.length > 0 && (
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 sm:gap-3">
          <div className="metric-card py-3.5">
            <p className="text-xs font-medium text-muted-foreground">订阅{targetLabel}</p>
            <p className="mt-1.5 text-[28px] leading-8 font-semibold tracking-[-0.03em] tabular-nums text-foreground">
              {targets.length}
            </p>
            <p className="mt-1 text-xs text-muted-foreground tabular-nums">
              已启用 {enabledCount} · 已禁用 {disabledCount}
            </p>
          </div>
          <div className="metric-card py-3.5">
            <p className="text-xs font-medium text-muted-foreground">投递目标总数</p>
            <p className="mt-1.5 text-[28px] leading-8 font-semibold tracking-[-0.03em] tabular-nums text-foreground">
              {destinationCount}
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              含 QQ 群与好友推送映射
            </p>
          </div>
          <div className="metric-card col-span-2 py-3.5 sm:col-span-1">
            <p className="text-xs font-medium text-muted-foreground">检查节奏</p>
            <p className="mt-1.5 text-[28px] leading-8 font-semibold tracking-[-0.03em] tabular-nums text-foreground">
              {pollSchedule
                ? pollSchedule.strategy === 'websocket_primary'
                  ? '实时'
                  : `${Math.round(pollSchedule.per_target_cycle_seconds)}s`
                : '—'}
            </p>
            <p className="mt-1 truncate text-xs text-muted-foreground">
              {pollSchedule
                ? pollSchedule.strategy === 'websocket_primary'
                  ? 'WebSocket 实时监听为主'
                  : `单目标约每 ${Math.round(pollSchedule.per_target_cycle_seconds)} 秒`
                : schedulePlaceholder}
            </p>
          </div>
        </div>
      )}

      {loading && targets.length === 0 && !error ? (
        <p className="card py-12 text-center text-sm text-muted-foreground">加载中…</p>
      ) : !loading && error && targets.length === 0 ? (
        <p className="card py-12 text-center text-sm text-muted-foreground">数据暂时无法加载</p>
      ) : !loading && targets.length === 0 && !showForm ? (
        <div className="card flex flex-col items-center justify-center gap-3 py-12 text-center">
          <p className="text-sm font-medium text-foreground">暂无{targetLabel}订阅</p>
          <p className="text-xs text-muted-foreground">添加订阅对象后，系统将按设定策略推送更新到指定 QQ 群或好友。</p>
          <button type="button" className="btn-primary mt-1" onClick={openCreate}>
            <Icon name="plus" className="size-4" />
            添加首个订阅
          </button>
        </div>
      ) : (
        <div className="space-y-3">
          {targets.length > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2.5">
              <div role="group" aria-label="状态筛选" className="inline-flex flex-wrap items-center gap-1">
                {(
                  [
                    ['all', '全部', targets.length],
                    ['enabled', '已启用', enabledCount],
                    ['disabled', '已禁用', disabledCount],
                  ] as const
                ).map(([key, label, count]) => {
                  const active = statusFilter === key
                  return (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setStatusFilter(key)}
                      className={`inline-flex h-8 items-center gap-1.5 rounded-[7px] px-2.5 text-xs font-medium transition-colors ${
                        active
                          ? 'bg-primary text-primary-foreground'
                          : 'border border-border bg-background text-muted-foreground hover:bg-hover hover:text-foreground'
                      }`}
                    >
                      {key === 'enabled' && (
                        <span
                          aria-hidden="true"
                          className={`size-1.5 rounded-full ${active ? 'bg-primary-foreground' : 'bg-[var(--status-success-fg)]'}`}
                        />
                      )}
                      {key === 'disabled' && (
                        <span
                          aria-hidden="true"
                          className={`size-1.5 rounded-full ${active ? 'bg-primary-foreground/70' : 'bg-icon-muted'}`}
                        />
                      )}
                      <span>{label}</span>
                      <span className={`tabular-nums ${active ? 'opacity-80' : 'text-muted-foreground'}`}>
                        {count}
                      </span>
                    </button>
                  )
                })}
              </div>

              <div className="relative w-full sm:w-64">
                <Icon name="search" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-icon-muted" />
                <input
                  type="search"
                  aria-label={`搜索名称或 ${idLabel}`}
                  className="input min-h-8 py-1.5 pl-8 text-xs"
                  placeholder={`搜索名称或 ${idLabel}`}
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </div>
            </div>
          )}

          {!showSplit ? (
            <>
              <div className="hidden md:block">
                {filteredTargets.length === 0 ? (
                  <div className="card flex flex-col items-center justify-center gap-2 py-12 text-center">
                    <p className="text-sm text-muted-foreground">没有匹配的{targetLabel}</p>
                    {(query.trim() || statusFilter !== 'all') && (
                      <button
                        type="button"
                        className="btn-secondary btn-compact"
                        onClick={resetFilters}
                      >
                        清除筛选
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="data-table-wrap">
                    <table className="data-table">
                      <thead className="data-table-head">
                        <tr>
                          <th scope="col" className="px-4 py-2.5 font-medium">
                            <span className="inline-flex items-center gap-2">
                              <span>{targetLabel}</span>
                              <span className="count-chip">{countLabel}</span>
                            </span>
                          </th>
                          <th scope="col" className="px-4 py-2.5 font-medium whitespace-nowrap">
                            推送目标
                          </th>
                          <th scope="col" className="px-4 py-2.5 font-medium whitespace-nowrap">
                            @全体
                          </th>
                          <th scope="col" className="px-4 py-2.5 font-medium whitespace-nowrap">
                            状态
                          </th>
                          <th scope="col" className="hidden px-4 py-2.5 font-medium whitespace-nowrap xl:table-cell">
                            创建时间
                          </th>
                          <th scope="col" className="px-4 py-2.5 text-right font-medium whitespace-nowrap">
                            操作
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-border/70">
                        {filteredTargets.map((target) => {
                          const targetId = getTargetId(target, type)
                          const displayName = getTargetDisplayName(target, type, targetLabel)
                          const xUserId = type === 'x' ? (target as XTarget).x_user_id : null

                          return (
                            <tr
                              key={target.id}
                              className="transition-colors hover:bg-hover"
                            >
                              <td className="max-w-[200px] px-4 py-3 align-middle xl:max-w-[280px]">
                                <button
                                  type="button"
                                  onClick={() => selectTarget(target)}
                                  className="group block w-full text-left focus-visible:rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                                >
                                  <p className="truncate text-sm font-medium text-foreground group-hover:underline">
                                    {displayName}
                                  </p>
                                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 font-mono text-xs text-muted-foreground">
                                    <span className="truncate">{targetId}</span>
                                    {type === 'x' && xUserId && (
                                      <span className="text-[11px] text-muted-foreground/80">
                                        · ID {xUserId}
                                      </span>
                                    )}
                                  </div>
                                </button>
                              </td>
                              <td className="px-4 py-3 align-middle whitespace-nowrap text-xs text-body tabular-nums">
                                <span>{target.group_ids.length} 个群</span>
                                <span className="mx-1.5 text-muted-foreground">·</span>
                                <span>{target.user_ids.length} 个好友</span>
                              </td>
                              <td className="px-4 py-3 align-middle whitespace-nowrap">
                                {target.at_all ? (
                                  <span className="badge-info text-[11px]">@全体</span>
                                ) : (
                                  <span className="text-xs text-muted-foreground">不@全体</span>
                                )}
                              </td>
                              <td className="px-4 py-3 align-middle whitespace-nowrap">
                                <span
                                  className={target.enabled ? 'badge-success text-[11px]' : 'badge-neutral text-[11px]'}
                                >
                                  <span
                                    aria-hidden="true"
                                    className={`size-1.5 rounded-full ${target.enabled ? 'bg-[var(--status-success-fg)]' : 'bg-icon-muted'}`}
                                  />
                                  {target.enabled ? '已启用' : '已禁用'}
                                </span>
                              </td>
                              <td className="hidden px-4 py-3 align-middle whitespace-nowrap text-xs text-muted-foreground tabular-nums xl:table-cell">
                                {formatDateTime(target.created_at)}
                              </td>
                              <td className="px-4 py-3 text-right align-middle whitespace-nowrap">
                                <div className="inline-flex items-center justify-end gap-1.5">
                                  <button
                                    type="button"
                                    className="btn-ghost btn-compact"
                                    onClick={() => selectTarget(target)}
                                  >
                                    详情
                                  </button>
                                  <button
                                    type="button"
                                    className="btn-secondary btn-compact"
                                    disabled={pendingWrites.has(target.id)}
                                    onClick={() => openEdit(target)}
                                  >
                                    编辑
                                  </button>
                                  {renderListDeleteButton(target)}
                                </div>
                              </td>
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {/* Mobile unselected view: compact stacked card list */}
              <div className="overflow-hidden rounded-[14px] border border-border bg-card md:hidden">
                <div className="flex items-center justify-between border-b border-border bg-surface-subtle px-3.5 py-2.5">
                  <p className="text-xs font-medium text-muted-foreground">{targetLabel}列表</p>
                  <span className="count-chip">{countLabel}</span>
                </div>
                {filteredTargets.length === 0 ? (
                  <div className="flex flex-col items-center justify-center gap-2 px-4 py-10 text-center">
                    <p className="text-sm text-muted-foreground">没有匹配的{targetLabel}</p>
                    {(query.trim() || statusFilter !== 'all') && (
                      <button
                        type="button"
                        className="btn-secondary btn-compact"
                        onClick={resetFilters}
                      >
                        清除筛选
                      </button>
                    )}
                  </div>
                ) : (
                  renderCompactListItems(filteredTargets)
                )}
              </div>
            </>
          ) : (
            <div
              className={`flex min-h-112 overflow-clip rounded-[14px] border border-border bg-card lg:min-h-[calc(100dvh-18rem)] ${
                targets.length > 0 ? 'lg:divide-x lg:divide-border' : ''
              }`}
            >
              {targets.length > 0 && (
                <aside
                  className={`w-full shrink-0 bg-card lg:w-72 xl:w-80 ${
                    listHiddenOnMobile ? 'hidden lg:block' : ''
                  }`}
                >
                  <div className="flex h-full max-h-128 flex-col lg:max-h-[calc(100dvh-18rem)]">
                    <div className="flex items-center justify-between border-b border-border bg-surface-subtle px-3.5 py-2.5">
                      <p className="text-xs font-medium text-muted-foreground">
                        {targetLabel}列表
                      </p>
                      <span className="count-chip">{countLabel}</span>
                    </div>
                    {filteredTargets.length === 0 ? (
                      <div className="flex flex-1 flex-col items-center justify-center gap-2 px-4 py-10 text-center">
                        <p className="text-sm text-muted-foreground">没有匹配的{targetLabel}</p>
                        {(query.trim() || statusFilter !== 'all') && (
                          <button
                            type="button"
                            className="btn-secondary btn-compact"
                            onClick={resetFilters}
                          >
                            清除筛选
                          </button>
                        )}
                      </div>
                    ) : (
                      renderCompactListItems(filteredTargets)
                    )}
                  </div>
                </aside>
              )}

              <section
                aria-label={showForm ? '订阅表单' : '订阅详情'}
                className={`min-w-0 flex-1 bg-card p-4 sm:p-5 ${
                  showForm || selectedTarget ? 'block' : 'hidden lg:block'
                }`}
              >
                {showForm ? (
                  <TargetForm
                    editingId={editingId}
                    form={form}
                    setForm={setForm}
                    editOriginalId={editOriginalId}
                    idLabel={idLabel}
                    type={type}
                    nameSource={nameSource}
                    groups={groups}
                    friends={friends}
                    dirty={dirty}
                    saveError={saveError}
                    onDiscard={discard}
                    conflict={conflict}
                    onKeepDraft={keepDraft}
                    onReviewConflict={reviewConflict}
                    onReload={() => void reloadEdit()}
                    saving={saving}
                    onSubmit={(e) => void handleSubmit(e)}
                    onCancel={() => leaveForm(resetForm, '取消编辑')}
                  />
                ) : selectedTarget ? (
                  <TargetDetail
                    key={selectedTarget.id}
                    target={selectedTarget}
                    type={type}
                    targetLabel={targetLabel}
                    groups={groups}
                    friends={friends}
                    rowBusy={pendingWrites.has(selectedTarget.id)}
                    refreshing={pendingWrites.get(selectedTarget.id) === 'refresh'}
                    subscriptionStatus={subscriptionStatus}
                    onClearSelection={clearSelection}
                    onToggleEnabled={toggleEnabled}
                    onToggleAtAll={toggleAtAll}
                    onEdit={openEdit}
                    onDelete={requestDelete}
                    onRefreshProfile={type === 'x' ? refreshProfile : undefined}
                  />
                ) : (
                  <div className="flex h-full min-h-80 items-center justify-center text-sm text-muted-foreground">
                    请从左侧选择一个{targetLabel}
                  </div>
                )}
              </section>
            </div>
          )}
        </div>
      )}

      {(!selectedTarget || showForm) && subscriptionStatus}

      {pendingDelete && (
        <ConfirmDialog
          open
          title="删除订阅"
          message={
            <div className="space-y-2 break-words">
              <p className="font-medium text-foreground">
                {pendingDelete.target.name && `${pendingDelete.target.name} · `}
                {idLabel} {getTargetId(pendingDelete.target, type)}
              </p>
              <p>{pendingDelete.conflict ? '订阅已变化，重新加载只会读取最新列表。核对后可重新选择删除。' : deleteImpact(pendingDelete.target)}</p>
            </div>
          }
          confirmLabel={pendingDelete.conflict ? '重新加载' : '确认删除'}
          confirmVariant={pendingDelete.conflict ? 'primary' : 'danger'}
          loading={pendingDelete.loading}
          error={pendingDelete.error}
          onCancel={cancelDelete}
          onConfirm={() => void handleDelete()}
        />
      )}
    </div>
  )
}
