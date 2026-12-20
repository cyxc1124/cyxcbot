import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Children, isValidElement, type ReactNode } from 'react'
import { ActiveBatchBanner } from './ActiveBatchBanner'
import { abortPushBatch, getRunningPushBatches } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { usePushPolling as runPollingHook } from './usePushPolling'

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
  getRunningPushBatches: vi.fn(),
  abortPushBatch: vi.fn(),
}))

const showToast = vi.hoisted(() => vi.fn())
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast }) }))

const getBatches = vi.mocked(getRunningPushBatches)
const batch = { id: 5, status: 'running' } as PushBatch
const read = vi.fn<(signal: AbortSignal) => Promise<void>>()
let unmount: (() => void) | undefined

function render(query = read) {
  hooks.cursor = 0
  return runPollingHook(query, '刷新失败')
}

function mount(query = read) {
  render(query)
  unmount = hooks.effect()
}

function deferredBatches() {
  let resolve!: (items: PushBatch[]) => void
  const pending = new Promise<PushBatch[]>((done) => { resolve = done })
  getBatches.mockReturnValueOnce(pending)
  return resolve
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.resetAllMocks()
  hooks.values = []
  getBatches.mockResolvedValue([batch])
  read.mockResolvedValue(undefined)
})

afterEach(() => {
  unmount?.()
  unmount = undefined
  vi.useRealTimers()
})

it('keeps previous progress during slow cursor pagination, without overlapping or starving polls', async () => {
  mount()
  await vi.advanceTimersByTimeAsync(0)
  const finish = deferredBatches()
  await vi.advanceTimersByTimeAsync(9000)
  await render().refresh()
  expect(read).toHaveBeenCalledTimes(2)
  expect(getBatches).toHaveBeenCalledTimes(2)
  expect(render().runningBatches).toEqual([batch])
  const many = Array.from({ length: 101 }, (_, id) => ({ ...batch, id }))
  finish(many)
  await vi.advanceTimersByTimeAsync(1999)
  expect(render().runningBatches).toEqual(many)
  expect(read).toHaveBeenCalledTimes(2)
  getBatches.mockResolvedValueOnce([])
  await vi.advanceTimersByTimeAsync(10000)
  expect(read).toHaveBeenCalledTimes(3)
  expect(render().runningBatches).toEqual([])
})

it('invalidates pre-write responses and preserves a confirmed abort on refresh failure', async () => {
  mount()
  await vi.advanceTimersByTimeAsync(0)
  const finish = deferredBatches()
  await vi.advanceTimersByTimeAsync(2000)
  render().beginWrite()
  expect(read.mock.calls[1][0].aborted).toBe(true)
  getBatches.mockRejectedValueOnce(new Error('暂不可用'))
  await render().finishWrite({ ...batch, status: 'aborted' })
  finish([batch])
  await vi.advanceTimersByTimeAsync(0)
  expect(render().runningBatches).toEqual([])
  expect(render().error).toBe('暂不可用')
})

it('uses the current filter after a write and discards reads completed after unmount', async () => {
  mount()
  await vi.advanceTimersByTimeAsync(0)
  const before = render()
  before.beginWrite()
  unmount?.()
  const filtered = vi.fn<typeof read>().mockResolvedValue(undefined)
  mount(filtered)
  expect(render(filtered).hasPage).toBe(false)
  const finish = deferredBatches()
  const post = before.finishWrite({ ...batch, id: 9 })
  expect(filtered).toHaveBeenCalledOnce()
  expect(render(filtered).runningBatches.map((b) => b.id)).toEqual([9, 5])
  unmount?.()
  expect(filtered.mock.calls[0][0].aborted).toBe(true)
  finish([batch])
  await post
  expect(render(filtered).runningBatches.map((b) => b.id)).toEqual([9, 5])
  expect(vi.getTimerCount()).toBe(0)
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
  expect(onUpdated).toHaveBeenCalledWith(status === 'unknown' ? undefined : returned)
})
