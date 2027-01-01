import type { ActionItem } from '../../utils/pendingPushAction'
import type { PushCategory, PushExecutionPhase, PushIgnoreResponse, PushItemActionResult, PushQueueItem, PushReleaseResponse } from '../../api/types'
import type { ToastType } from '../../contexts/ToastContext'

export interface BacklogModalState {
  pendingCount: number | null
  open: boolean
  dismissedWhilePositive: boolean
}

export function createBacklogModalState(): BacklogModalState {
  return {
    pendingCount: null,
    open: false,
    dismissedWhilePositive: false,
  }
}

/**
 * Update Dashboard backlog alert state on a successful pending_count fetch.
 * - count === 0: auto-closes modal and resets dismissed flag so a future 0 -> >0 reminds again.
 * - count > 0: opens modal unless user already dismissed while staying positive on this visit;
 *   always refreshes pendingCount so an open modal shows live count.
 */
export function applyBacklogCount(state: BacklogModalState, count: number): BacklogModalState {
  const normalized = Math.max(0, Math.floor(count))
  if (normalized === 0) {
    return {
      pendingCount: 0,
      open: false,
      dismissedWhilePositive: false,
    }
  }
  return {
    pendingCount: normalized,
    open: state.dismissedWhilePositive ? false : true,
    dismissedWhilePositive: state.dismissedWhilePositive,
  }
}

/** User clicked 「稍后处理」, close button, or pressed Esc. Never mutates queue state. */
export function dismissBacklogModal(state: BacklogModalState): BacklogModalState {
  return {
    ...state,
    open: false,
    dismissedWhilePositive: true,
  }
}

/** Query error must NEVER be treated as zero or alter existing modal state. */
export function handleBacklogQueryError(state: BacklogModalState): BacklogModalState {
  return state
}

// 版本变化后只保留复核提示，直到管理员重新勾选或离开本页。
export type QueueSelection = Map<number, number | 'changed'>

export function toggleSelectedItem(selected: QueueSelection, item: PushQueueItem): QueueSelection {
  const next = new Map(selected)
  if (next.get(item.id) === item.version) next.delete(item.id)
  else next.set(item.id, item.version)
  return next
}

export function selectAllVisible(items: PushQueueItem[]): QueueSelection {
  return new Map(items.filter((item) => item.status === 'pending').map(({ id, version }) => [id, version]))
}

export function removedSelectionCount(previous: QueueSelection, current: QueueSelection) {
  let count = 0
  for (const [id, version] of previous) {
    if (version !== 'changed' && !current.has(id)) count++
  }
  return count
}

export function reconcileSelection(selected: QueueSelection, items: PushQueueItem[]): QueueSelection {
  const next: QueueSelection = new Map()
  for (const { id, version, status } of items) {
    if (status !== 'pending' || !selected.has(id)) continue
    next.set(id, selected.get(id) === version ? version : 'changed')
  }
  return next
}

export function summarizeSelection(chosen: ActionItem[]) {
  const recipients = chosen.flatMap((item) =>
    item.targets
      .filter((t) => !t.owner_batch_id && ['pending', 'failed', 'uncertain'].includes(t.status))
      .map((target) => ({ item, target })),
  )
  const uniqueTargets = new Set(recipients.map(({ target }) =>
    `${target.channel}:${target.target_type}:${target.target_id}`,
  ))
  return {
    itemCount: chosen.length,
    uniqueTargetCount: uniqueTargets.size,
    recipients,
  }
}

export function actionStatusSummary(results: PushItemActionResult[]): string {
  const labels: Record<string, string> = {
    queued: '已排队',
    sending: '投递中',
    pending: '仍有待处理目标',
    ignored: '已结束处理',
    completed: '已完成',
    expired: '已失效',
  }
  const counts = new Map<string, number>()
  for (const { status, current_status } of results) {
    if (!current_status || (status !== 'accepted' && status !== 'ignored')) continue
    counts.set(current_status, (counts.get(current_status) ?? 0) + 1)
  }
  return [...counts].map(([key, count]) => `${count} 条${labels[key] ?? key}`).join('，')
}

function originalRefusal(action: '忽略' | '放行', reason?: string): [ToastType, string] {
  return ['error', `原命令首次处理时未${action}${reason ? `（${reason}）` : ''}。请核对最新状态后重新选择。`]
}

export function ignoreFeedback(response: PushIgnoreResponse, retry: boolean): [ToastType, string] {
  const { ignored_ids, results } = response
  const conflicts = results.filter(r => r.status !== 'ignored')
  if (!ignored_ids.length) {
    if (retry) return originalRefusal('忽略', conflicts[0]?.message)
    return ['error', conflicts[0]?.message || '所选消息已处理，请核对发送记录']
  }
  const summary = `已忽略 ${ignored_ids.length} 条消息的待处理目标`
  const rejected = conflicts.length ? `。${conflicts.length} 条未执行（${conflicts[0].message}）` : ''
  // 重试只返回首次决定。当前目标状态由提交后的队列和记录查询核实。
  if (retry) return ['info', `首次受理时${summary}${rejected}。请在待发送和发送记录中核对最新状态。`]
  const statuses = actionStatusSummary(results)
  return [conflicts.length ? 'info' : 'success', `${summary}${statuses ? `（受理时有 ${statuses}）` : ''}${rejected}`]
}

export function releaseFeedback(response: PushReleaseResponse, retry = false): [ToastType, string] {
  const { accepted_ids, batch, results } = response
  const conflicts = results.filter(item => item.status !== 'accepted')
  if (!accepted_ids.length) {
    if (retry) return originalRefusal('放行', conflicts[0]?.message)
    return ['error', conflicts[0]?.message || '所选消息当前无法放行，请刷新后重试']
  }

  // 幂等重试返回原始受理决议，只有 batch 反映本次查询时的执行状态。
  const rejected = conflicts.length ? `。${retry ? '首次处理时有 ' : ''}${conflicts.length} 条未执行（${conflicts[0].message}）` : ''
  const remaining = results.filter(item => item.status === 'accepted' && item.current_status === 'pending').length
  const pending = remaining ? `，受理时有 ${remaining} 条消息仍有待处理目标` : ''
  if (!batch) {
    return ['info', `已受理 ${accepted_ids.length} 条消息，批次状态未知，请先核实发送记录${pending}${rejected}`]
  }
  const status = batchStatusMeta(batch.status, batch.execution_phase).label
  const summary = `放行批次 #${batch.id} ${status}（${accepted_ids.length} 条消息）${pending}${rejected}`
  if (batch.status === 'running') {
    return ['info', `${summary}。间隔 ${batch.interval_seconds} 秒，${batch.at_all ? '开启' : '关闭'} @全体`]
  }
  if (batch.status === 'completed') {
    return [conflicts.length || remaining ? 'info' : 'success', summary]
  }
  return [batch.status === 'failed' ? 'error' : 'info', `${summary}。再次放行前请先核实送达情况，避免重复发送`]
}

export const CATEGORY_OPTIONS: { value: PushCategory; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'bilibili_dynamic', label: 'B 站动态' },
  { value: 'bilibili_live', label: 'B 站直播' },
  { value: 'x_tweet', label: 'X 推文' },
]

export function pushSourceLabel(platform: string, eventType: string): string {
  const source = platform === 'bilibili' ? 'B 站' : platform === 'x' ? 'X' : platform
  switch (eventType) {
    case 'dynamic':
      return `${source}动态`
    case 'video':
      return `${source} · 新投稿视频`
    case 'pinned':
      return `${source} · 置顶变更`
    case 'live_start':
      return `${source} · 正在直播`
    case 'live_end':
      return `${source} · 直播下播`
    case 'tweet':
      return `${source} 推文`
    default:
      return [source, eventType].filter(Boolean).join(' · ')
  }
}

export function enqueueReasonLabel(reason: string, statusReason: string | null): string {
  if (!reason?.trim()) return statusReason?.trim() || '待处理'
  switch (reason) {
    case 'offline_backlog':
      return '离线积压'
    case 'channel_offline':
      return '通道离线'
    case 'online_timeout':
      return '在线推送超时'
    case 'unreliable_event_time':
      return '发布时间不可靠'
    case 'x_account_changed':
      return 'X 账号已变化'
    case 'legacy_pending':
      return '旧版本待投递'
    case 'pinned_change_backlog':
      return '离线置顶变更'
    case 'live_recovery':
      return '离线直播恢复'
    default:
      return reason
  }
}

export function mediaStatusMeta(status: string): { label: string; className: string; isWarning: boolean } {
  switch (status) {
    case 'available':
      return { label: '媒体已就绪', className: 'badge-success', isWarning: false }
    case 'deferred':
      return { label: '放行时生成图片', className: 'badge-info', isWarning: false }
    case 'partial_missing':
      return { label: '部分媒体缺失', className: 'badge-warning', isWarning: true }
    case 'missing':
      return { label: '媒体缺失', className: 'badge-danger', isWarning: true }
    case 'degraded':
      return { label: '降级可用', className: 'badge-warning', isWarning: true }
    default:
      return { label: '纯文本', className: 'badge-neutral', isWarning: false }
  }
}

export function partLabel(key: string): string {
  if (key === 'prefix') return '@全体提示'
  const match = /^body:(\d+)$/.exec(key)
  return match ? `正文第 ${Number(match[1]) + 1} 段` : key
}

export function attemptStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    reserved: '等待回执',
    confirmed: '已确认送达',
    unknown: '送达待核实',
    legacy_unknown: '历史回执待核实',
    rejected: '请求被拒绝',
    not_sent: '未提交',
    missing: '素材缺失',
  }
  return labels[status] ?? status
}

export function targetStatusMeta(status: string): { label: string; className: string } {
  switch (status) {
    case 'queued':
      return { label: '已排队', className: 'badge-info' }
    case 'recovering':
      return { label: '等待回收', className: 'badge-warning' }
    case 'stopping':
      return { label: '正在中止', className: 'badge-warning' }
    case 'sending':
      return { label: '投递中', className: 'badge-info' }
    case 'uncertain':
      return { label: '送达待核实', className: 'badge-warning' }
    case 'sent':
      return { label: '已送达', className: 'badge-success' }
    case 'pending':
      return { label: '待发送', className: 'badge-info' }
    case 'failed':
      return { label: '失败待重试', className: 'badge-warning' }
    case 'rejected':
      return { label: '平台拒绝', className: 'badge-danger' }
    case 'unsubscribed':
      return { label: '已取消订阅', className: 'badge-neutral' }
    case 'skipped':
      return { label: '已跳过', className: 'badge-neutral' }
    default:
      return { label: status, className: 'badge-neutral' }
  }
}

export function outcomeMeta(outcome: string, action?: string, incomplete = false): { label: string; className: string } {
  if (incomplete && outcome === 'success') {
    return { label: '原记录成功，目标未核实', className: 'badge-warning' }
  }
  if (action === 'ignore') {
    return outcome === 'partial'
      ? { label: '已忽略剩余待处理目标', className: 'badge-warning' }
      : { label: '已忽略整条消息', className: 'badge-neutral' }
  }
  switch (outcome) {
    case 'success':
      return { label: '成功', className: 'badge-success' }
    case 'partial':
      return { label: '部分完成', className: 'badge-warning' }
    case 'failed':
      return { label: '失败', className: 'badge-danger' }
    case 'aborted':
      return { label: '已中止', className: 'badge-warning' }
    case 'ignored':
      return { label: '已忽略', className: 'badge-neutral' }
    case 'expired':
      return { label: '已失效', className: 'badge-neutral' }
    default:
      return { label: outcome, className: 'badge-neutral' }
  }
}

export function batchStatusMeta(status: string, phase?: PushExecutionPhase): { label: string; className: string } {
  if (status === 'running' && (phase === 'queued' || phase === 'recovering' || phase === 'stopping')) {
    return targetStatusMeta(phase)
  }
  switch (status) {
    case 'running':
      return { label: '执行中', className: 'badge-info' }
    case 'completed':
      return { label: '已完成', className: 'badge-success' }
    case 'partial':
      return { label: '部分完成', className: 'badge-warning' }
    case 'aborted':
      return { label: '已中止', className: 'badge-warning' }
    case 'failed':
      return { label: '失败', className: 'badge-danger' }
    default:
      return { label: status, className: 'badge-neutral' }
  }
}

export function channelLabel(channel: string): string {
  if (channel === 'onebot') return 'OneBot'
  if (channel === 'official_qq') return '官方 Bot'
  return channel
}

export function targetTypeLabel(targetType: string): string {
  return targetType === 'user' ? '好友' : '群'
}

export function isRecordExpired(
  outcome: string,
  queueItemStatus: string | null | undefined,
): boolean {
  if (outcome === 'expired') return true
  const isRetryable = outcome === 'partial' || outcome === 'failed' || outcome === 'aborted'
  return isRetryable && queueItemStatus === 'expired'
}

export function validatePushSettingsInput(intervalRaw: string, timeoutRaw: string): string | null {
  const intervalTrimmed = intervalRaw.trim()
  if (!/^\d+$/.test(intervalTrimmed)) {
    return '同一目标发送间隔必须为 1–3600 之间的正整数（秒）'
  }
  const interval = Number(intervalTrimmed)
  if (!Number.isSafeInteger(interval) || interval < 1 || interval > 3600) {
    return '同一目标发送间隔必须为 1–3600 之间的正整数（秒）'
  }
  const timeoutTrimmed = timeoutRaw.trim()
  if (!/^\d+$/.test(timeoutTrimmed)) {
    return 'B 站动态在线自动推送时限必须为 0–10080 之间的整数（分钟）'
  }
  const timeout = Number(timeoutTrimmed)
  if (!Number.isSafeInteger(timeout) || timeout < 0 || timeout > 10080) {
    return 'B 站动态在线自动推送时限必须为 0–10080 之间的整数（分钟）'
  }
  return null
}

// 确认后重试沿用原操作 ID。
export function createCommandId() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16).padStart(8, '0')).join('')
}
