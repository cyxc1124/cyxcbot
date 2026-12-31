import { describe, expect, it } from 'vitest'
import type { PushQueueItem, PushReleaseResponse } from '../../api/types'
import {
  actionStatusSummary,
  applyBacklogCount,
  createBacklogModalState,
  dismissBacklogModal,
  enqueueReasonLabel,
  handleBacklogQueryError,
  ignoreFeedback,
  isRecordExpired,
  outcomeMeta,
  pushSourceLabel,
  reconcileSelection,
  removedSelectionCount,
  releaseFeedback,
  selectAllVisible,
  summarizeSelection,
  toggleSelectedItem,
  validatePushSettingsInput,
} from './pushHelpers'

it.each([
  ['bilibili', 'dynamic', 'B 站动态'],
  ['x', 'tweet', 'X 推文'],
  ['bilibili', 'pinned', 'B 站 · 置顶变更'],
  ['bilibili', 'live_end', 'B 站 · 直播下播'],
  ['other', 'new_event', 'other · new_event'],
])('shows the platform once for %s / %s', (platform, type, text) => {
  expect(pushSourceLabel(platform, type)).toBe(text)
})

function replay(status: string): PushReleaseResponse {
  return {
    batch: {
      id: 2, status, execution_phase: 'finished', created_by: 'admin', total_items: 1,
      completed_items: status === 'completed' ? 1 : 0, failed_items: status === 'failed' ? 1 : 0,
      aborted_items: status === 'aborted' ? 1 : 0, interval_seconds: 1, at_all: false,
      abort_requested: false, error: null, created_at: '', started_at: '', finished_at: '', updated_at: '',
    },
    accepted_ids: [1],
    results: [{ item_id: 1, status: 'accepted', current_status: 'queued', message: '已加入放行批次' }],
    interval_seconds: 1,
    at_all: false,
  }
}

it.each([
  ['completed', 'success', '已完成'],
  ['failed', 'error', '失败'],
  ['partial', 'info', '部分完成'],
  ['aborted', 'info', '已中止'],
])('uses the current %s batch instead of the original queued decision', (status, type, label) => {
  const [level, message] = releaseFeedback(replay(status))
  expect(level).toBe(type)
  expect(message).toContain(`批次 #2 ${label}`)
  expect(message).not.toContain('已排队')
  if (status !== 'completed') expect(message).toContain('核实送达')
})

it('preserves unresolved recipients and rejection details even on replay or missing batch', () => {
  const res = replay('completed')
  res.results[0].current_status = 'pending'
  const conflict = { item_id: 3, status: 'conflict' as const, current_status: 'pending', message: '版本变化' }
  res.results.push(conflict)
  expect(releaseFeedback(res)).toEqual(['info', expect.stringContaining('仍有待处理目标')])
  expect(releaseFeedback(res)[1]).toContain('1 条未执行（版本变化）')
  res.batch = null
  expect(releaseFeedback(res)).toEqual(['info', expect.stringContaining('批次状态未知')])
  expect(releaseFeedback({ ...res, accepted_ids: [], results: [conflict] })).toEqual(['error', '版本变化'])
  expect(releaseFeedback(res, true)[1]).toContain('首次处理时有 1 条未执行（版本变化）')
  const [, replayed] = releaseFeedback({ ...res, accepted_ids: [], results: [conflict] }, true)
  expect(replayed).toContain('原命令首次处理时未放行（版本变化）')
  expect(replayed).toContain('核对最新状态后重新选择')
})

it.each([
  ['queued', '已排队'],
  ['running', '执行中'],
  ['stopping', '正在中止'],
  ['recovering', '等待回收'],
] as const)('reports the actual %s phase of a running batch', (phase, label) => {
  const res = replay('running')
  const batch = { ...res.batch!, execution_phase: phase, finished_at: null }
  const [level, message] = releaseFeedback({ ...res, batch })
  expect(level).toBe('info')
  expect(message).toContain(`批次 #2 ${label}`)
  expect(message).toContain('间隔 1 秒，关闭 @全体')
})

it('uses the status explanation only when the queue reason is blank', () => {
  expect(enqueueReasonLabel('offline_backlog', '其他原因')).toBe('离线积压')
  expect(enqueueReasonLabel('', '通道离线或连接已变化')).toBe('通道离线或连接已变化')
  expect(enqueueReasonLabel(' ', null)).toBe('待处理')
})

function makeItem(id: number, targets: PushQueueItem['targets']): PushQueueItem {
  return {
    id,
    platform: 'bilibili',
    source_plugin: 'dynamic_monitor',
    event_type: 'dynamic',
    source_key: '100',
    source_name: '测试UP',
    event_id: `dyn-${id}`,
    event_time: '2026-12-18T06:00:00Z',
    event_time_reliable: true,
    observed_at: '2026-12-18T10:00:00Z',
    enqueue_reason: 'offline_backlog',
    status: 'pending',
    status_reason: null,
    last_outcome: null,
    last_attempt_at: null,
    summary: `摘要 ${id}`,
    source_url: `https://t.bilibili.com/${id}`,
    media_status: 'deferred',
    media_note: null,
    at_all_configured: false,
    current_batch_id: null,
    version: 1,
    created_at: '2026-12-18T10:00:00Z',
    updated_at: '2026-12-18T10:00:00Z',
    target_counts: {
      total: targets.length,
      pending: targets.filter((t) => t.status === 'pending').length,
      sent: targets.filter((t) => t.status === 'sent').length,
      failed: targets.filter((t) => t.status === 'failed').length,
      rejected: targets.filter((t) => t.status === 'rejected').length,
      unsubscribed: targets.filter((t) => t.status === 'unsubscribed').length,
    },
    targets,
  }
}

describe('Dashboard backlog modal state machine', () => {
  it('stays closed when pending_count is 0 and opens when entering with backlog', () => {
    const empty = applyBacklogCount(createBacklogModalState(), 0)
    expect(empty.open).toBe(false)
    expect(empty.pendingCount).toBe(0)

    const withBacklog = applyBacklogCount(createBacklogModalState(), 12)
    expect(withBacklog.open).toBe(true)
    expect(withBacklog.pendingCount).toBe(12)
  })

  it('opens when count transitions from 0 to positive during stay', () => {
    let state = applyBacklogCount(createBacklogModalState(), 0)
    expect(state.open).toBe(false)

    state = applyBacklogCount(state, 5)
    expect(state.open).toBe(true)
    expect(state.pendingCount).toBe(5)
  })

  it('does not re-open on periodic refresh after dismiss until count clears to 0 or user re-enters', () => {
    let state = applyBacklogCount(createBacklogModalState(), 12)
    state = dismissBacklogModal(state)
    expect(state.open).toBe(false)

    // Subsequent 30s refreshes with non-zero backlog must NOT disturb the admin.
    state = applyBacklogCount(state, 12)
    expect(state.open).toBe(false)
    state = applyBacklogCount(state, 15)
    expect(state.open).toBe(false)
    expect(state.pendingCount).toBe(15)

    // Query error during stay is NOT treated as 0 and must not reset dismissed flag.
    state = handleBacklogQueryError(state)
    state = applyBacklogCount(state, 15)
    expect(state.open).toBe(false)

    // Backlog cleared to 0 by another admin -> resets dismissed flag.
    state = applyBacklogCount(state, 0)
    expect(state.open).toBe(false)

    // New backlog appears after clearing -> reminds again!
    state = applyBacklogCount(state, 3)
    expect(state.open).toBe(true)
    expect(state.pendingCount).toBe(3)

    // Re-entering Dashboard creates fresh state and reminds again when count > 0.
    const reentered = applyBacklogCount(createBacklogModalState(), 3)
    expect(reentered.open).toBe(true)
  })

  it('updates live count while open and auto-closes when another admin clears all backlog', () => {
    let state = applyBacklogCount(createBacklogModalState(), 12)
    state = applyBacklogCount(state, 4)
    expect(state.open).toBe(true)
    expect(state.pendingCount).toBe(4)

    // Failure while open keeps modal visible with last known count.
    state = handleBacklogQueryError(state)
    expect(state.open).toBe(true)
    expect(state.pendingCount).toBe(4)

    // Cleared to 0 -> auto-closes!
    state = applyBacklogCount(state, 0)
    expect(state.open).toBe(false)
    expect(state.pendingCount).toBe(0)
  })
})

describe('Selection and settings validation helpers', () => {
  it('computes distinct pending/failed targets across selected items only', () => {
    const item1 = makeItem(1, [
      { id: 1, channel: 'onebot', target_type: 'group', target_id: '10001', status: 'pending', part_progress: 0, total_parts: null, last_error: null, sent_at: null },
      { id: 2, channel: 'onebot', target_type: 'group', target_id: '10002', status: 'sent', part_progress: 1, total_parts: 1, last_error: null, sent_at: '2026-12-18T06:01:00Z' },
    ])
    const item2 = makeItem(2, [
      { id: 3, channel: 'onebot', target_type: 'group', target_id: '10001', status: 'failed', part_progress: 0, total_parts: null, last_error: 'timeout', sent_at: null },
      { id: 4, channel: 'official_qq', target_type: 'group', target_id: 'OPENID_1', status: 'pending', part_progress: 1, total_parts: 3, last_error: null, sent_at: null },
    ])
    const item3 = makeItem(3, [
      { id: 5, channel: 'onebot', target_type: 'group', target_id: '99999', status: 'pending', part_progress: 0, total_parts: null, last_error: null, sent_at: null },
    ])

    let selected = selectAllVisible([item1, item2, item3])
    selected = toggleSelectedItem(selected, item3)
    const summary = summarizeSelection([item1, item2, item3].filter((item) => selected.get(item.id) === item.version))
    expect(summary).toMatchObject({ itemCount: 2, uniqueTargetCount: 2 })
    expect(summary.recipients.map(({ target }) => target.id)).toEqual([1, 3, 4])
  })

  it('requires a new selection after version changes and drops rows that left the page', () => {
    const first = makeItem(1, [])
    const other = makeItem(2, [])
    const newer = { ...first, version: 2 }
    const initial = selectAllVisible([first, other, makeItem(3, [])])
    const changed = reconcileSelection(initial, [newer, other])
    expect([...changed]).toEqual([[1, 'changed'], [2, 1]])
    expect([...reconcileSelection(changed, [newer, other])]).toEqual([...changed])
    expect(toggleSelectedItem(changed, newer).get(1)).toBe(2)
    expect(initial.get(1)).toBe(1)
  })

  it('rejects non-positive interval, empty/non-decimal input, and negative dynamic online timeout', () => {
    expect(validatePushSettingsInput('15', '0')).toBeNull()
    expect(validatePushSettingsInput(' 1 ', ' 240 ')).toBeNull()
    expect(validatePushSettingsInput('0', '0')).not.toBeNull()
    expect(validatePushSettingsInput('-5', '0')).not.toBeNull()
    expect(validatePushSettingsInput('15', '-1')).not.toBeNull()
    expect(validatePushSettingsInput('3601', '0')).not.toBeNull()
    expect(validatePushSettingsInput('15', '')).not.toBeNull()
    expect(validatePushSettingsInput('15', '   ')).not.toBeNull()
    expect(validatePushSettingsInput('', '0')).not.toBeNull()
    expect(validatePushSettingsInput('1e2', '0')).not.toBeNull()
    expect(validatePushSettingsInput('15', '0x10')).not.toBeNull()
  })

  it('does not show expired badge on historical success/ignored records when reopened item later expires', () => {
    expect(isRecordExpired('success', 'expired')).toBe(false)
    expect(isRecordExpired('ignored', 'expired')).toBe(false)
    expect(isRecordExpired('expired', 'expired')).toBe(true)
    expect(isRecordExpired('partial', 'expired')).toBe(true)
    expect(isRecordExpired('failed', 'expired')).toBe(true)
    expect(isRecordExpired('aborted', 'expired')).toBe(true)
    expect(isRecordExpired('failed', 'pending')).toBe(false)
  })
})

it('separates the action from the resulting status when only some recipients are handled', () => {
  expect(actionStatusSummary([
    { item_id: 1, status: 'accepted', current_status: 'pending', message: '' },
    { item_id: 2, status: 'conflict', current_status: 'pending', message: '' },
  ])).toContain('1 条仍有待处理目标')
  expect(actionStatusSummary([
    { item_id: 1, status: 'ignored', current_status: 'sending', message: '' },
  ])).toContain('1 条投递中')
  expect(outcomeMeta('partial', 'ignore').label).toBe('已忽略剩余待处理目标')
  expect(outcomeMeta('ignored', 'ignore').label).toBe('已忽略整条消息')
  expect(outcomeMeta('partial', 'release').label).toBe('部分完成')
})

it('distinguishes the original ignore decision from current delivery progress on replay', () => {
  const res = {
    ignored_ids: [1],
    results: [{ item_id: 1, status: 'ignored' as const, current_status: 'sending', message: '' }],
  }
  expect(ignoreFeedback(res, false)).toEqual(['success', expect.stringContaining('受理时有 1 条投递中')])
  const [level, feedback] = ignoreFeedback(res, true)
  expect(level).toBe('info')
  expect(feedback).toContain('首次受理时已忽略 1 条消息的待处理目标')
  expect(feedback).not.toContain('投递中')
  const conflict = { item_id: 2, status: 'conflict' as const, current_status: null, message: '版本变化' }
  expect(ignoreFeedback({ ...res, results: [...res.results, conflict] }, true)[1]).toContain('1 条未执行（版本变化）')
  expect(ignoreFeedback({ ignored_ids: [], results: [conflict] }, false)).toEqual(['error', '版本变化'])
  expect(ignoreFeedback({ ignored_ids: [], results: [conflict] }, true)[1]).toContain('原命令首次处理时未忽略（版本变化）')
})

it('notifies only for selected rows that leave the page', () => {
  const previous = new Map<number, number | 'changed'>([[1, 3], [2, 1], [3, 'changed']])
  const next = reconcileSelection(previous, [{ id: 1, version: 4, status: 'pending' } as PushQueueItem])
  expect(removedSelectionCount(previous, next)).toBe(1)
  expect(next.get(1)).toBe('changed')
  expect(removedSelectionCount(next, new Map())).toBe(0)
})

it('qualifies legacy success when recipient evidence is incomplete', () => {
  expect(outcomeMeta('success', 'push', true).label).toContain('目标未核实')
  expect(outcomeMeta('success', 'push', false).label).toBe('成功')
})
