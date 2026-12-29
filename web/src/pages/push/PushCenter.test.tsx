import { QueryClientProvider } from '@tanstack/react-query'
import { createPushClient } from './queries'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { PushBacklogModal } from '../../components/PushBacklogModal'
import { findNavigation, navigationSections } from '../../constants/navigation'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import type { PushQueueItem } from '../../api/types'
import { ReleaseDialog } from './ReleaseDialog'

vi.mock('../../contexts/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}))

describe('Push Management Center UI components & navigation', () => {
  it.each([
    [undefined, true, true],
    [false, true, true],
    [true, true, false],
    [undefined, false, false],
  ] as const)('keeps uncertain delivery separate from failed targets (original=%s, failed online=%s)', (
    original, failedOnline, enabled,
  ) => {
    const item = {
      id: 7, targets: [
        { id: 1, target_id: '10001', status: 'sent' },
        { id: 2, target_id: '10002', status: 'uncertain', channel_available: true },
        { id: 3, target_id: '10003', status: 'failed', channel_available: failedOnline },
      ],
    } as PushQueueItem
    const html = renderToStaticMarkup(
      <ReleaseDialog
        selection={[item]} intervalSeconds={15} submitting={false}
        originalAllowUncertain={original} error={original === undefined ? undefined : '回执丢失'}
        onCancel={() => {}} onConfirm={() => {}}
      />,
    )
    expect(html).not.toContain('10001')
    expect(html).toContain('10002')
    expect(html).toContain('10003')
    expect(html.includes('本次不发')).toBe(original !== true)
    expect(html.includes('type="checkbox"')).toBe(original !== false)
    const confirm = html.match(/<button[^>]*>确认放行<\/button>/)?.[0]
    expect(confirm).toBeDefined()
    expect(confirm?.includes('disabled')).toBe(!enabled)
  })

  it('registers independent 推送管理 navigation section with queue, records, and settings', () => {
    const section = navigationSections.find((s) => s.section === '推送管理')
    expect(section).toBeDefined()
    expect(findNavigation('/push/queue')?.item.label).toBe('待发送')
    expect(findNavigation('/push/records')?.item.label).toBe('发送记录')
    expect(findNavigation('/push/settings')?.item.label).toBe('推送设置')
  })

  it('renders PushBacklogModal with exact reference copy when open and count > 0', () => {
    const html = renderToStaticMarkup(
      <PushBacklogModal
        open={true}
        count={12}
        onGoToQueue={() => {}}
        onDismiss={() => {}}
      />,
    )
    expect(html).toContain('有积压消息尚未发送')
    expect(html).toContain('还有 12 条消息等待你处理。你可以前往「待发送」选择补发、保留或忽略。')
    expect(html).toContain('前往处理')
    expect(html).toContain('稍后处理')
    expect(html).toContain('role="dialog"')
  })

  it('renders nothing for PushBacklogModal when closed or count is 0', () => {
    expect(
      renderToStaticMarkup(
        <PushBacklogModal open={false} count={12} onGoToQueue={() => {}} onDismiss={() => {}} />,
      ),
    ).toBe('')
    expect(
      renderToStaticMarkup(
        <PushBacklogModal open={true} count={0} onGoToQueue={() => {}} onDismiss={() => {}} />,
      ),
    ).toBe('')
  })

  it('renders ActiveBatchBanner progress and abort control for running batches only', () => {
    const banner = (
      <ActiveBatchBanner
        batches={[
          {
            id: 7,
            status: 'running',
            created_by: 'admin',
            total_items: 4,
            completed_items: 1,
            failed_items: 0,
            aborted_items: 0,
            interval_seconds: 15,
            at_all: false,
            abort_requested: false,
            error: null,
            created_at: '2026-12-18T10:00:00Z',
            started_at: '2026-12-18T10:00:00Z',
            finished_at: null,
            updated_at: '2026-12-18T10:00:15Z',
          },
        ]}
        onUpdated={() => {}}
      />
    )
    const html = renderToStaticMarkup(
      <QueryClientProvider client={createPushClient()}>{banner}</QueryClientProvider>,
    )
    expect(html).toContain('补发批次 #7')
    expect(html).toContain('中止批次')
    expect(html).toContain('间隔 15 秒')
    expect(html).toContain('关闭 @全体')
  })
})

it('identifies each degraded item before a release without warning about healthy media', () => {
  const selection = [
    { id: 7, summary: '活动海报', media_status: 'missing', media_note: '原图已丢失', targets: [] },
    { id: 8, media_status: 'partial_missing', media_note: '缺失 1/2 项', targets: [] },
    { id: 9, media_status: 'degraded', media_note: null, targets: [] },
    { id: 10, media_status: 'available', media_note: null, targets: [] },
  ] as unknown as PushQueueItem[]
  const html = renderToStaticMarkup(
    <ReleaseDialog selection={selection} intervalSeconds={15} submitting={false}
      onCancel={() => {}} onConfirm={() => {}} />,
  )
  expect(html).toContain('仅发送文字')
  expect(html).toContain('活动海报')
  expect(html).toContain('原图已丢失')
  expect(html).toContain('缺失 1/2 项')
  expect(html).toContain('降级可用')
  for (const id of [7, 8, 9]) expect(html).toContain('消息 #' + id)
  expect(html).not.toContain('消息 #10')
})
