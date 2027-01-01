import { afterEach, expect, it, vi } from 'vitest'
import { useMonitorActions } from './useMonitorActions'

const hooks = vi.hoisted(() => ({
  values: [] as unknown[],
  index: 0,
  beginRender() { this.index = 0 },
  toast: vi.fn(),
}))
vi.mock('react', () => ({
  useState(initial: unknown) {
    const index = hooks.index++
    if (!(index in hooks.values)) hooks.values[index] = initial
    return [hooks.values[index], (value: unknown) => { hooks.values[index] = value }]
  },
  useCallback: (callback: unknown) => callback,
  useRef: (current: unknown) => hooks.values[hooks.index++] ??= { current },
  useEffect: vi.fn(),
}))
vi.mock('./useMountAsync', () => ({ useMountAsync: vi.fn() }))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: hooks.toast }) }))

afterEach(() => {
  hooks.values = []
  hooks.toast.mockClear()
})

it.each([
  ['success', { success: true, message: 'Checked 1 room(s)' }],
  ['error', { success: false, message: '检查失败' }],
  ['info', { success: false, message: '待补查', result: { deferred_uids: ['123'] } }],
] as const)('keeps the %s receipt across failed status refreshes', async (type, receipt) => {
  const check = vi.fn().mockResolvedValue(receipt)
  const getStatus = vi.fn()
    .mockRejectedValueOnce(new Error('服务离线'))
    .mockRejectedValueOnce(new Error('请求超时'))
    .mockResolvedValue({ poll_schedule: { target_count: 1 } })
  function Actions() {
    hooks.beginRender()
    return useMonitorActions(getStatus, check)
  }

  await Actions().onCheck()
  const label = `检查结果「${receipt.message}」，监控状态刷新失败`
  expect(Actions().statusError).toBe(`${label}。服务离线`)
  Actions().retryStatus!()
  await vi.waitFor(() => expect(Actions().statusError).toBe(`${label}。请求超时`))
  Actions().retryStatus!()
  await vi.waitFor(() => expect(Actions().statusError).toBe(''))
  expect(Actions().pollSchedule).toEqual({ target_count: 1 })
  expect(getStatus).toHaveBeenCalledTimes(3)
  expect(check).toHaveBeenCalledOnce()
  expect(hooks.toast.mock.calls).toEqual([[type, receipt.message]])
})

it('disables the stale retry when a newer result is refreshing status', async () => {
  let fail!: (error: Error) => void
  const getStatus = vi.fn()
    .mockRejectedValueOnce(new Error('读取失败'))
    .mockImplementationOnce(() => new Promise((_, reject) => { fail = reject }))
  const check = vi.fn().mockResolvedValue({ success: true, message: '最新检查已完成' })
  function Actions() {
    hooks.beginRender()
    return useMonitorActions(getStatus, check)
  }
  await Actions().onTargetsChanged('订阅已更新')
  expect(Actions().retryStatus).toBeDefined()
  const checking = Actions().onCheck()
  await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2))
  expect(Actions().retryStatus).toBeUndefined()
  fail(new Error('读取超时'))
  await checking
  expect(Actions().statusError).toBe('检查结果「最新检查已完成」，监控状态刷新失败。读取超时')
  expect(Actions().retryStatus).toBeDefined()
})

it('reports a rejected check without requesting a status refresh', async () => {
  const getStatus = vi.fn()
  const check = vi.fn().mockRejectedValue(new Error('检查请求被拒绝'))
  function Actions() {
    hooks.beginRender()
    return useMonitorActions(getStatus, check)
  }

  await Actions().onCheck()
  expect(Actions()).toMatchObject({ checking: false, statusError: '' })
  expect(hooks.toast.mock.calls).toEqual([['error', '检查请求被拒绝']])
  expect(getStatus).not.toHaveBeenCalled()
})

it.each(['before', 'after'])('drops stale check receipts when the old read fails %s another check is rejected', async timing => {
  let fail!: (error: Error) => void
  const getStatus = vi.fn()
    .mockImplementationOnce(() => new Promise((_, reject) => { fail = reject }))
    .mockRejectedValueOnce(new Error('重试超时'))
    .mockResolvedValue({ poll_schedule: { target_count: 1 } })
  const check = vi.fn()
    .mockResolvedValueOnce({ success: true, message: '上轮检查成功' })
    .mockRejectedValueOnce(new Error('新检查被拒绝'))
  function Actions() {
    hooks.beginRender()
    return useMonitorActions(getStatus, check)
  }

  const first = Actions().onCheck()
  await vi.waitFor(() => expect(getStatus).toHaveBeenCalledOnce())
  if (timing === 'before') {
    fail(new Error('状态超时'))
    await first
    expect(Actions().statusError).toContain('上轮检查成功')
  }
  await Actions().onCheck()
  expect(hooks.toast).toHaveBeenLastCalledWith('error', '新检查被拒绝')
  if (timing === 'after') {
    fail(new Error('状态超时'))
    await first
  }
  expect(Actions().statusError).toBe('监控状态加载失败。状态超时')
  Actions().retryStatus!()
  await vi.waitFor(() => expect(Actions().statusError).toBe('监控状态加载失败。重试超时'))
  Actions().retryStatus!()
  await vi.waitFor(() => expect(Actions().statusError).toBe(''))
  expect(getStatus).toHaveBeenCalledTimes(3)
  expect(check).toHaveBeenCalledTimes(2)
})

it('keeps a subscription receipt across a rejected check and status retry', async () => {
  const getStatus = vi.fn()
    .mockRejectedValueOnce(new Error('状态超时'))
    .mockRejectedValueOnce(new Error('重试超时'))
  const check = vi.fn().mockRejectedValue(new Error('新检查被拒绝'))
  function Actions() {
    hooks.beginRender()
    return useMonitorActions(getStatus, check)
  }

  await Actions().onTargetsChanged('订阅已更新')
  await Actions().onCheck()
  expect(Actions().statusError).toBe('订阅已更新，监控状态刷新失败。状态超时')
  Actions().retryStatus!()
  await vi.waitFor(() => expect(Actions().statusError).toBe('订阅已更新，监控状态刷新失败。重试超时'))
  expect(getStatus).toHaveBeenCalledTimes(2)
  expect(check).toHaveBeenCalledOnce()
})
