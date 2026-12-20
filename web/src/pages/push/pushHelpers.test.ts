import { describe, expect, it } from 'vitest'
import type { PushQueueItem } from '../../api/types'
import {
  actionStatusSummary,
  applyBacklogCount,
  createBacklogModalState,
  dismissBacklogModal,
  handleBacklogQueryError,
  isRecordExpired,
  outcomeMeta,
  reconcileSelection,
  selectAllVisible,
  summarizeSelection,
  toggleSelectedItem,
  validatePushSettingsInput,
} from './pushHelpers'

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
