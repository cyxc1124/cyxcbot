import { isValidElement, type ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { DouyinQrLogin } from './DouyinQrLogin'

const hooks = vi.hoisted(() => ({ slots: [] as unknown[], cursor: 0 }))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useState(initial: unknown) {
    const index = hooks.cursor++
    if (!(index in hooks.slots)) hooks.slots[index] = initial
    return [hooks.slots[index], (value: unknown) => { hooks.slots[index] = value }]
  },
  useRef(initial: unknown) {
    const index = hooks.cursor++
    return hooks.slots[index] ??= { current: initial }
  },
  useCallback: <T,>(callback: T) => callback,
  useEffect: vi.fn(),
}))

function button(node: ReactNode, text: string): (() => void) | undefined {
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = button(child, text)
      if (found) return found
    }
  }
  if (!isValidElement<{ children?: ReactNode; disabled?: boolean; onClick?: () => void }>(node)) return
  if (node.type === 'button' && node.props.children === text && !node.props.disabled) return node.props.onClick
  return button(node.props.children, text)
}

afterEach(() => vi.unstubAllGlobals())

it('starts a fresh Douyin login after cancel and only cleans up the late session', async () => {
  const onSuccess = vi.fn()
  const onError = vi.fn()
  const replies: ((response: Response) => void)[] = []
  // Even if an old response wins the abort race, it must not own the new poll.
  const requests = vi.fn<typeof fetch>(() => new Promise<Response>((resolve) => replies.push(resolve)))
  vi.stubGlobal('fetch', requests)

  function click(text: string) {
    hooks.cursor = 0
    const press = button(DouyinQrLogin({ onSuccess, onError }), text)
    expect(press).toBeDefined()
    press!()
  }

  click('获取二维码')
  click('取消')
  click('获取二维码')
  expect(requests).toHaveBeenCalledTimes(2)
  const [[, first], [, second]] = requests.mock.calls
  expect(first?.signal?.aborted).toBe(true)
  expect(second?.signal?.aborted).toBe(false)
  expect(second?.cache).toBe('no-store')

  replies[1](Response.json({ session_id: 'new', image_base64: 'new-image' }))
  await vi.waitFor(() => expect(requests).toHaveBeenCalledTimes(3))
  expect(requests.mock.calls[2][0]).toBe('/api/v1/douyin/login/qrcode/poll')
  expect(requests.mock.calls[2][1]?.body).toBe(JSON.stringify({ session_id: 'new' }))
  expect(requests.mock.calls[2][1]?.signal).toBe(second?.signal)

  replies[0](Response.json({ session_id: 'old', image_base64: 'old-image' }))
  await vi.waitFor(() => expect(requests).toHaveBeenCalledTimes(4))
  expect(requests.mock.calls[3][0]).toBe('/api/v1/douyin/login/qrcode/cancel')
  expect(requests.mock.calls[3][1]?.body).toBe(JSON.stringify({ session_id: 'old' }))
  expect(second?.signal?.aborted).toBe(false)
  replies[3](Response.json({ success: true }))
  replies[2](Response.json({ success: true, configured: true }))
  await vi.waitFor(() => expect(onSuccess).toHaveBeenCalledOnce())
  expect(onError).not.toHaveBeenCalled()
})
