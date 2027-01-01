import type { FormEvent } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { getLiveTargets, refreshXTargetProfile } from '../api/client'
import { useRustShopItems } from './useRustShopItems'
import { useTargetMappings } from './useTargetMappings'

const hooks = vi.hoisted(() => ({
  state: [] as unknown[],
  index: 0,
  beginRender() { this.index = 0 },
}))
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
    hooks.beginRender()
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
    hooks.beginRender()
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

function delayedWritesAndReads(path: string, initial: unknown) {
  const writes: { url: string; body: unknown; finish: (response: Response) => void }[] = []
  const reads: ((response: Response) => void)[] = []
  let first = true
  vi.stubGlobal('fetch', (url: string, options: RequestInit) => {
    if (options.method) {
      return new Promise<Response>(finish => {
        writes.push({ url, body: JSON.parse(String(options.body)), finish })
      })
    }
    if (url !== path) return Response.json({})
    if (first) {
      first = false
      return Response.json(initial)
    }
    return new Promise<Response>(finish => { reads.push(finish) })
  })
  return { writes, reads }
}

it('edits price from the saved item before either list refresh can update it', async () => {
  const a = { ...revision, id: 1, item_id: 'wood', name: 'Wood', points_cost: 1, sort_order: 0, enabled: true }
  const b = { ...a, id: 2, item_id: 'stone', name: 'Stone' }
  const { writes, reads } = delayedWritesAndReads('/api/v1/rust-shop/items', { items: [a, b] })
  const Editor = () => {
    hooks.beginRender()
    return useRustShopItems()
  }
  Editor().retryLoad()
  await vi.waitFor(() => expect(Editor().items).toEqual([a, b]))
  const first = Editor().handleToggleEnabled(a)
  const second = Editor().handleToggleEnabled(b)
  expect(Editor().togglingIds).toEqual(new Set([1, 2]))
  Editor().openEdit(a)
  expect(Editor().showForm).toBe(false)
  const savedA = { ...a, enabled: false }
  const savedB = { ...b, enabled: false }
  writes[0].finish(Response.json(savedA))
  await vi.waitFor(() => expect(reads).toHaveLength(1))
  expect(Editor().togglingIds).toEqual(new Set([2]))
  writes[1].finish(Response.json(savedB))
  await vi.waitFor(() => expect(reads).toHaveLength(2))
  reads[0](Response.json({ items: [savedA, b] }))
  await first
  expect(Editor().items).toEqual([savedA, savedB])
  Editor().openEdit(Editor().items[0])
  expect(Editor().form.enabled).toBe(false)
  expect(Editor().dirty).toBe(false)
  Editor().setForm((form) => ({ ...form, points_cost: '7' }))
  expect(Editor().dirty).toBe(true)
  const saving = Editor().handleSubmit({ preventDefault: vi.fn() } as unknown as FormEvent)
  expect(writes[2].body).toEqual({ points_cost: 7 })
  const updated = { ...savedA, points_cost: 7 }
  writes[2].finish(Response.json(updated))
  await vi.waitFor(() => expect(reads).toHaveLength(3))
  reads[1](Response.json({ items: [savedA, savedB] }))
  reads[2](Response.json({ detail: 'reload failed' }, { status: 503 }))
  await Promise.all([second, saving])
  expect(Editor().items).toEqual([updated, savedB])
})

it('edits a subscription using the version from the write while the list refresh is pending', async () => {
  const a = { ...revision, id: 1, uid: '11', name: 'A', enabled: true, at_all: false, group_ids: ['1'], user_ids: [] }
  const b = { ...a, id: 2, uid: '22', name: 'B' }
  const { writes, reads } = delayedWritesAndReads('/api/v1/dynamic-targets', [a, b])
  const Editor = () => {
    hooks.beginRender()
    return useTargetMappings({ type: 'dynamic' })
  }
  Editor().retryLoad()
  await vi.waitFor(() => expect(Editor().targets).toEqual([a, b]))
  const first = Editor().toggleEnabled(a, false)
  const second = Editor().toggleAtAll(b, true)
  expect([...Editor().pendingWrites.keys()]).toEqual([1, 2])
  const saved = { ...a, enabled: false, updated_at: '2026-12-01T12:10:01.543210Z' }
  writes[0].finish(Response.json(saved))
  await vi.waitFor(() => expect(reads).toHaveLength(1))
  expect([...Editor().pendingWrites.keys()]).toEqual([2])
  writes[1].finish(Response.json({ ...b, at_all: true }))
  await vi.waitFor(() => expect(reads).toHaveLength(2))
  reads[0](Response.json([saved, b]))
  await first
  Editor().openEdit(Editor().targets[0])
  expect(Editor().form.enabled).toBe(false)
  Editor().setForm(form => ({ ...form, name: 'Edited' }))
  const saving = Editor().handleSubmit({ preventDefault: vi.fn() } as unknown as FormEvent)
  expect(new URL(writes[2].url, 'https://admin.test').searchParams.get('updated_at')).toBe(saved.updated_at)
  writes[2].finish(Response.json({ ...saved, name: 'Edited' }))
  await vi.waitFor(() => expect(reads).toHaveLength(3))
  reads[1](Response.json([saved, b]))
  reads[2](Response.json({ detail: 'reload failed' }, { status: 503 }))
  await Promise.all([second, saving])
  expect(Editor().targets[0]).toMatchObject({ ...saved, name: 'Edited' })
})
