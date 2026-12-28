import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Children, isValidElement, type ReactNode } from 'react'
import { MutationObserver, type MutationObserverOptions } from '@tanstack/react-query'
import { createPushClient, finishPushWrite, keys } from './queries'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import { abortPushBatch, getPushBatch } from '../../api/client'
import type { PushBatch } from '../../api/types'
const hooks = vi.hoisted(() => ({
  effect: () => () => {},
}))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useEffect(effect: () => () => void) { hooks.effect = effect },
  useRef: (current: unknown) => ({ current }),
}))
let client: ReturnType<typeof createPushClient>
vi.mock('@tanstack/react-query', async original => ({
  ...await original<typeof import('@tanstack/react-query')>(),
  useQueryClient: () => client,
  useMutation(options: MutationObserverOptions) {
    const observer = new MutationObserver(client, options)
    return { mutateAsync: observer.mutate }
  },
  useMutationState: () => [],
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
  client = createPushClient()
  client.setQueryDefaults(keys.running, { gcTime: Infinity })
  client.setQueryData(keys.running, [batch])
})

afterEach(() => {
  client.clear()
  vi.useRealTimers()
})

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
  expect(showToast.mock.calls[0][1]).not.toContain('待处理 3 条')
  expect(onUpdated).toHaveBeenCalledWith(status === 'unknown' ? undefined : returned)
})

it('does not start a verification request under a new admin after leaving the route', async () => {
  vi.mocked(abortPushBatch).mockRejectedValue(new Error('登录状态已更新'))
  const click = abortButton(ActiveBatchBanner({ batches: [batch], onUpdated: vi.fn() }))!
  const unmount = hooks.effect()
  click()
  unmount()
  await vi.advanceTimersByTimeAsync(0)
  expect(getPushBatch).not.toHaveBeenCalled()
  expect(showToast).not.toHaveBeenCalled()
})

it('allows abort retry immediately after a failed POST while page reconciliation is pending', async () => {
  vi.mocked(abortPushBatch).mockRejectedValue(new Error('503'))
  const onUpdated = vi.fn(() => new Promise<void>(() => {}))
  const click = abortButton(ActiveBatchBanner({ batches: [batch], onUpdated }))!
  click()
  click()
  await vi.advanceTimersByTimeAsync(0)
  expect(abortPushBatch).toHaveBeenCalledOnce()
  expect(client.getQueryData(keys.unconfirmedAborts)).toEqual([batch.id])
  expect(onUpdated).toHaveBeenCalledWith(undefined)
  expect(showToast).toHaveBeenCalledWith('error', '503')
  click()
  await vi.advanceTimersByTimeAsync(0)
  expect(abortPushBatch).toHaveBeenCalledTimes(2)
})

it.each([
  { ...batch, abort_requested: true },
  { ...batch, status: 'completed' },
])('keeps an ambiguous abort across page unmount until the batch is checked', async checked => {
  vi.mocked(abortPushBatch).mockRejectedValue(new Error('结果未确认'))
  const click = abortButton(ActiveBatchBanner({ batches: [batch], onUpdated: vi.fn() }))!
  const unmount = hooks.effect()
  click()
  unmount()
  await vi.advanceTimersByTimeAsync(0)
  expect(client.getQueryData(keys.unconfirmedAborts)).toEqual([batch.id])
  expect(showToast).not.toHaveBeenCalled()
  finishPushWrite(client, checked)
  expect(client.getQueryData(keys.unconfirmedAborts)).toEqual([])
  expect(abortPushBatch).toHaveBeenCalledOnce()
})
