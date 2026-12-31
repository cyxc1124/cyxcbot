import { afterEach, expect, it, vi } from 'vitest'
import { getLiveTargets, refreshXTargetProfile } from '../api/client'
import { useRustShopItems } from './useRustShopItems'
import { useTargetMappings } from './useTargetMappings'

const hooks = vi.hoisted(() => ({ state: [] as unknown[], index: 0 }))
vi.mock('react', () => ({
  useCallback: (callback: unknown) => callback,
  useMemo: (create: () => unknown) => create(),
  useRef: (current: unknown) => hooks.state[hooks.index++] ??= { current },
  useState(initial: unknown) {
    const index = hooks.index++
    if (!(index in hooks.state)) hooks.state[index] = typeof initial === 'function' ? initial() : initial
    return [hooks.state[index], (value: unknown) => {
      hooks.state[index] = typeof value === 'function' ? value(hooks.state[index]) : value
    }]
  },
}))
vi.mock('./useMountAsync', () => ({ useMountAsync: vi.fn() }))
vi.mock('./useLoadingOnKeyChange', () => ({ useLoadingOnKeyChange: () => [false, vi.fn()] }))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))

afterEach(() => {
  hooks.state = []
  hooks.index = 0
  vi.unstubAllGlobals()
})

function delayFirstRead(path: string, latest: unknown) {
  let finish!: (response: Response) => void
  const first = new Promise<Response>(resolve => { finish = resolve })
  const read = vi.fn().mockReturnValueOnce(first).mockImplementation(() => Response.json(latest))
  const writes: string[] = []
  vi.stubGlobal('fetch', (url: string, options: RequestInit) => {
    if (options.method) writes.push(url)
    else if (url === path) return read()
    return Response.json({})
  })
  return { read, finish, writes }
}

const revision = { created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T12:00:00.123456Z' }

it('shares concurrent reads until a write to that resource completes', async () => {
  const { read, finish } = delayFirstRead('/api/v1/live-targets', [])
  const first = getLiveTargets()
  await refreshXTargetProfile({ id: 3, ...revision })
  const second = getLiveTargets()
  expect(read).toHaveBeenCalledOnce()
  finish(Response.json([]))
  await Promise.all([first, second])
})

it.each(['dynamic', 'live', 'x'] as const)('keeps the latest %s rows and version after a delayed refresh', async type => {
  const row = (id: number) => ({
    ...revision, id, name: null, group_ids: ['1'], user_ids: [], enabled: true, at_all: false,
    ...{
      dynamic: { uid: String(id) },
      live: { room_id: String(id) },
      x: { username: `user${id}`, x_user_id: null },
    }[type],
  })
  const a = row(1)
  const b = row(2)
  const savedA = { ...a, enabled: false }
  const savedB = { ...b, enabled: false, updated_at: '2026-12-01T12:00:00.654321Z' }
  const { read, finish, writes } = delayFirstRead(`/api/v1/${type}-targets`, [savedA, savedB])
  const Editor = () => {
    hooks.index = 0
    return useTargetMappings({ type })
  }
  const first = Editor().toggleEnabled(a, false)
  await vi.waitFor(() => expect(read).toHaveBeenCalledOnce())
  const second = Editor().toggleEnabled(b, false)
  await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(2))
  await second
  finish(Response.json([savedA, b]))
  await first
  const current = Editor()
  expect(current.targets).toEqual([savedA, savedB])
  await current.toggleAtAll(current.targets[1], true)
  expect(new URL(writes[2], 'https://admin.test').searchParams.get('updated_at')).toBe(savedB.updated_at)
})

it.each([200, 503])('ignores an older shop refresh with status %i after a second write', async status => {
  const a = { ...revision, id: 1, item_id: 'wood', name: 'Wood', points_cost: 1, sort_order: 0, enabled: true }
  const b = { ...a, id: 2, item_id: 'stone' }
  const latest = { items: [a, b].map(item => ({ ...item, enabled: false })) }
  const { read, finish } = delayFirstRead('/api/v1/rust-shop/items', latest)
  const Editor = () => {
    hooks.index = 0
    return useRustShopItems()
  }
  const first = Editor().handleToggleEnabled(a)
  await vi.waitFor(() => expect(read).toHaveBeenCalledOnce())
  const second = Editor().handleToggleEnabled(b)
  await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(2))
  await second
  finish(Response.json({ items: [latest.items[0], b] }, { status }))
  await first
  expect(Editor()).toMatchObject({ items: latest.items, error: '' })
})
