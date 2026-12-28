import { afterEach, expect, it, vi } from 'vitest'
import { bindAdminSession, ignorePushItems, releasePushItems } from './client'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const items = [{ id: 17, version: 3 }]

it.each([
  ['放行', () => releasePushItems(items, 'keep-id', true, 12)],
  ['忽略', () => ignorePushItems(items, '', 'keep-id')],
] as const)('bounds %s even when only the response body stalls', async (label, submit) => {
  bindAdminSession('admin', vi.fn())
  vi.useFakeTimers()
  const json = vi.fn(() => new Promise<never>(() => {}))
  const send = vi.fn().mockResolvedValue({ status: 200, ok: true, json })
  vi.stubGlobal('fetch', send)
  const result = expect(submit()).rejects.toThrow(`${label}请求超时，结果未确认`)
  await vi.advanceTimersByTimeAsync(8000)
  await result
  expect(json).toHaveBeenCalledOnce()
  expect(send).toHaveBeenCalledOnce()
  expect(send.mock.calls[0][1].signal.aborted).toBe(true)
  expect(vi.getTimerCount()).toBe(0)
})
