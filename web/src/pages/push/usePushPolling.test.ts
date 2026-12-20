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

it('reads idle pages just once after the running query, including empty lists', async () => {
  getBatches.mockResolvedValue([])
  mount()
  await vi.advanceTimersByTimeAsync(10000)
  expect(getBatches).toHaveBeenCalledOnce()
  expect(read).toHaveBeenCalledOnce()
  expect(render()).toMatchObject({ hasPage: true, loading: false, error: '' })
  expect(vi.getTimerCount()).toBe(0)
})

it.each(['initial', 'poll', 'write'])('re-reads the page after a slow empty running query on %s', async (phase) => {
  if (phase !== 'initial') {
    mount()
    await vi.advanceTimersByTimeAsync(0)
    read.mockClear()
  }
  const finish = deferredBatches()
  let pending = 0
  let visible = -1
  read.mockImplementation(async () => { visible = pending })
  if (phase === 'initial') mount()
  if (phase === 'write') {
    render().beginWrite()
    void render().finishWrite(batch)
  }
  await vi.advanceTimersByTimeAsync(3000)
  expect(read).toHaveBeenCalledOnce()
  expect(visible).toBe(0)
  expect(render().hasPage).toBe(true)
  pending = 1
  finish([])
  await vi.advanceTimersByTimeAsync(10000)
  expect(read).toHaveBeenCalledTimes(2)
  expect(visible).toBe(1)
  expect(render().runningBatches).toEqual([])
  expect(vi.getTimerCount()).toBe(0)
})

it('cancels an older page that is still in flight when the last batch ends', async () => {
  const finish = deferredBatches()
  let finishOld!: () => void
  read.mockImplementationOnce(() => new Promise<void>((resolve) => { finishOld = resolve }))
  mount()
  await vi.advanceTimersByTimeAsync(500)
  expect(read.mock.calls[0][0].aborted).toBe(false)
  finish([])
  await vi.advanceTimersByTimeAsync(0)
  expect(read.mock.calls[0][0].aborted).toBe(true)
  expect(read).toHaveBeenCalledTimes(2)
  expect(render().hasPage).toBe(true)
  finishOld()
  await vi.advanceTimersByTimeAsync(5000)
  expect(render().error).toBe('')
  expect(vi.getTimerCount()).toBe(0)
})

it('aborts sibling fetches on the first page failure without cancelling running pagination', async () => {
  const finish = deferredBatches()
  const cancelled = vi.fn()
  read.mockImplementation(async (signal) => {
    await Promise.all([
      new Promise<void>((resolve) => signal.addEventListener('abort', () => {
        cancelled()
        resolve()
      })),
      Promise.reject(new Error('设置读取失败')),
    ])
  })
  mount()
  await vi.advanceTimersByTimeAsync(3000)
  expect(cancelled).toHaveBeenCalledOnce()
  expect(getBatches.mock.calls[0][0]?.aborted).toBe(false)
  expect(render().error).toBe('设置读取失败')
  finish([batch])
  await vi.advanceTimersByTimeAsync(2000)
  expect(render().runningBatches).toEqual([batch])
  expect(cancelled).toHaveBeenCalledTimes(2)
  unmount?.()
  const filtered = vi.fn<typeof read>().mockResolvedValue(undefined)
  getBatches.mockResolvedValue([])
  mount(filtered)
  await vi.advanceTimersByTimeAsync(5000)
  expect(read).toHaveBeenCalledTimes(2)
  expect(filtered).toHaveBeenCalledOnce()
  expect(render(filtered).error).toBe('')
})

it('keeps visible data on a failed final read and bounds retries until manual refresh', async () => {
  const finish = deferredBatches()
  getBatches.mockResolvedValue([])
  mount()
  await vi.advanceTimersByTimeAsync(500)
  read.mockRejectedValue(new Error('刷新中断'))
  finish([])
  await vi.advanceTimersByTimeAsync(1999)
  expect(render()).toMatchObject({ hasPage: true, error: '刷新中断' })
  expect(read).toHaveBeenCalledTimes(2)
  await vi.advanceTimersByTimeAsync(10000)
  expect(read).toHaveBeenCalledTimes(3)
  expect(vi.getTimerCount()).toBe(0)
  read.mockResolvedValue(undefined)
  await render().refresh()
  expect(render().error).toBe('')
})

it('recovers on the next attempt when the running list fails but the page loads', async () => {
  getBatches.mockRejectedValueOnce(new Error('批次读取失败')).mockResolvedValue([])
  mount()
  await vi.advanceTimersByTimeAsync(1999)
  expect(render()).toMatchObject({ hasPage: true, error: '批次读取失败' })
  expect(getBatches).toHaveBeenCalledOnce()
  await vi.advanceTimersByTimeAsync(10000)
  expect(getBatches).toHaveBeenCalledTimes(2)
  expect(read).toHaveBeenCalledTimes(2)
  expect(render().error).toBe('')
  expect(vi.getTimerCount()).toBe(0)
})

it('ignores late errors from the final read after switching filters', async () => {
  const finish = deferredBatches()
  mount()
  await vi.advanceTimersByTimeAsync(500)
  let failOld!: () => void
  read.mockImplementationOnce(() => new Promise<void>((_, reject) => {
    failOld = () => reject(new Error('旧筛选刷新失败'))
  }))
  finish([])
  await vi.advanceTimersByTimeAsync(0)
  expect(read).toHaveBeenCalledTimes(2)
  unmount?.()
  expect(read.mock.calls[1][0].aborted).toBe(true)
  getBatches.mockResolvedValue([])
  const filtered = vi.fn<typeof read>().mockResolvedValue(undefined)
  mount(filtered)
  await vi.advanceTimersByTimeAsync(0)
  failOld()
  await vi.advanceTimersByTimeAsync(5000)
  expect(filtered).toHaveBeenCalledOnce()
  expect(render(filtered)).toMatchObject({ hasPage: true, error: '' })
  expect(vi.getTimerCount()).toBe(0)
})

it('invalidates pre-write responses and preserves a confirmed abort on refresh failure', async () => {
  mount()
  await vi.advanceTimersByTimeAsync(0)
  const finish = deferredBatches()
  await vi.advanceTimersByTimeAsync(2200)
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
  await vi.advanceTimersByTimeAsync(200)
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
