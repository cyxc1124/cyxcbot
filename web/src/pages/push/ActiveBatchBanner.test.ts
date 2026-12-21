import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Children, isValidElement, type ReactNode } from 'react'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import { abortPushBatch, getPushBatch } from '../../api/client'
import type { PushBatch } from '../../api/types'
const hooks = vi.hoisted(() => ({
  values: [] as unknown[],
  cursor: 0,
  effect: () => () => {},
}))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useEffect(effect: () => () => void) { hooks.effect = effect },
  useState(initial: unknown) {
    const i = hooks.cursor++
    if (!(i in hooks.values)) hooks.values[i] = typeof initial === 'function' ? initial() : initial
    return [hooks.values[i], (next: unknown) => {
      hooks.values[i] = typeof next === 'function' ? next(hooks.values[i]) : next
    }]
  },
  useRef(initial: unknown) {
    const i = hooks.cursor++
    return hooks.values[i] ??= { current: initial }
  },
}))
vi.mock('../../api/client', () => ({
  ApiClientError: class extends Error {},
  abortPushBatch: vi.fn(),
  getPushBatch: vi.fn(),
}))

const showToast = vi.hoisted(() => vi.fn())
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast }) }))

const batch = { id: 5, status: 'running' } as PushBatch
beforeEach(() => {
  vi.useFakeTimers()
  vi.resetAllMocks()
  hooks.cursor = 0
  hooks.values = []
})

afterEach(() => vi.useRealTimers())

function abortButton(node: ReactNode): (() => void) | undefined {
  for (const child of Children.toArray(node)) {
    if (!isValidElement<{ children: ReactNode; onClick?: () => void }>(child)) continue
    if (child.type === 'button') return child.props.onClick
    const nested = abortButton(child.props.children)
    if (nested) return nested
  }
}

it.each([
  ['running', 'info', '正在中止'],
  ['completed', 'info', '已完成'],
  ['aborted', 'success', '剩余目标'],
  ['unknown', 'error', '状态未知'],
])('handles the actual abort response %s and prevents duplicate requests', async (status, kind, message) => {
  const returned = { ...batch, status, abort_requested: true }
  vi.mocked(abortPushBatch).mockResolvedValue({ batch: returned, pending_count: 3 })
  const onUpdating = vi.fn()
  const onUpdated = vi.fn()
  const click = abortButton(ActiveBatchBanner({ batches: [batch], onUpdating, onUpdated }))!
  click()
  click()
  await vi.advanceTimersByTimeAsync(0)
  expect(abortPushBatch).toHaveBeenCalledOnce()
  expect(onUpdating).toHaveBeenCalledOnce()
  expect(showToast).toHaveBeenCalledWith(kind, expect.stringContaining(message))
  expect(onUpdated).toHaveBeenCalledWith(status === 'unknown' ? undefined : returned)
})

it('allows abort retry immediately after a failed POST while page reconciliation is pending', async () => {
  vi.mocked(abortPushBatch).mockRejectedValue(new Error('503'))
  vi.mocked(getPushBatch).mockReturnValue(new Promise(() => {}))
  const onUpdated = vi.fn(() => new Promise<void>(() => {}))
  const click = abortButton(ActiveBatchBanner({ batches: [batch], onUpdated }))!
  click()
  click()
  await vi.advanceTimersByTimeAsync(0)
  expect(abortPushBatch).toHaveBeenCalledOnce()
  expect(getPushBatch).toHaveBeenCalledWith(batch.id)
  expect(onUpdated).toHaveBeenCalledWith(undefined)
  expect(showToast).toHaveBeenCalledWith('error', '503')
  click()
  await vi.advanceTimersByTimeAsync(0)
  expect(abortPushBatch).toHaveBeenCalledTimes(2)
})

it.each([
  { ...batch, abort_requested: true },
  { ...batch, status: 'completed' },
])('applies a confirmed batch after an ambiguous POST without waiting for the list', async checked => {
  vi.mocked(abortPushBatch).mockRejectedValue(new Error('结果未确认'))
  vi.mocked(getPushBatch).mockResolvedValue(checked)
  const onUpdated = vi.fn(() => new Promise<void>(() => {}))
  abortButton(ActiveBatchBanner({ batches: [batch], onUpdated }))!()
  await vi.advanceTimersByTimeAsync(0)
  expect(onUpdated).toHaveBeenLastCalledWith(checked)
  expect(abortPushBatch).toHaveBeenCalledOnce()
})
