import type { FormEvent } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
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

const a = {
  id: 1, uid: '101', name: 'A', enabled: true, at_all: false, group_ids: ['1'], user_ids: [],
  created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z',
}
const b = { ...a, id: 2, uid: '102', name: 'B' }

function Editor() {
  hooks.beginRender()
  return useTargetMappings({ type: 'dynamic' })
}

function submit() {
  return Editor().handleSubmit({ preventDefault: vi.fn() } as unknown as FormEvent)
}

function delaySaves() {
  const replies: ((response: Response) => void)[] = []
  vi.stubGlobal('fetch', (url: string, options: RequestInit) => {
    if (options.method) return new Promise<Response>(resolve => replies.push(resolve))
    return Response.json(url === '/api/v1/dynamic-targets' ? [a, b] : {})
  })
  return replies
}

afterEach(() => {
  hooks.state = []
  vi.unstubAllGlobals()
})

it('keeps a newly opened draft when an earlier edit succeeds', async () => {
  const replies = delaySaves()
  Editor().openEdit(a)
  Editor().setForm(form => ({ ...form, name: 'edit A' }))
  const first = submit()
  expect(Editor().saving).toBe(true)
  Editor().openCreate()
  Editor().setForm(form => ({ ...form, id: '103', name: 'C' }))
  replies[0](Response.json(a))
  await first
  expect(Editor()).toMatchObject({
    selectedId: null, editingId: null, showForm: true, saving: false, form: { id: '103', name: 'C' },
    targets: [a, b],
  })
})

it('preserves edits after cancelling and reopening the same subscription', async () => {
  const replies = delaySaves()
  Editor().openEdit(a)
  Editor().setForm(form => ({ ...form, name: 'edit A' }))
  const saving = submit()
  Editor().resetForm()
  Editor().openEdit(a)
  Editor().setForm(form => ({ ...form, name: 'reopened' }))
  replies[0](Response.json(a))
  await saving
  expect(Editor()).toMatchObject({ editingId: a.id, showForm: true, saving: false, form: { name: 'reopened' } })
})

it('does not select a late creation or unlock the next edit while it is saving', async () => {
  const replies = delaySaves()
  Editor().openCreate()
  Editor().setForm(form => ({ ...form, id: a.uid, group_ids: a.group_ids }))
  const first = submit()
  Editor().selectTarget(b)
  Editor().openEdit(b)
  Editor().setForm(form => ({ ...form, name: 'B draft' }))
  const second = submit()
  replies[0](Response.json(a))
  await first
  expect(Editor()).toMatchObject({ selectedId: b.id, editingId: b.id, saving: true, form: { name: 'B draft' } })
  replies[1](Response.json({ detail: 'conflict' }, { status: 409 }))
  await second
  expect(Editor()).toMatchObject({ selectedId: b.id, showForm: true, saving: false, form: { name: 'B draft' } })
})

it('selects the created subscription only while its form is still current', async () => {
  const replies = delaySaves()
  Editor().openCreate()
  Editor().setForm(form => ({ ...form, id: a.uid, group_ids: a.group_ids }))
  const saving = submit()
  replies[0](Response.json(a))
  await saving
  expect(Editor()).toMatchObject({ selectedId: a.id, showForm: false, saving: false })
})

it('keeps the draft and restores submission after a rejected write', async () => {
  const replies = delaySaves()
  Editor().openEdit(a)
  Editor().setForm(form => ({ ...form, name: '草稿' }))
  const first = submit()
  await submit()
  expect(replies).toHaveLength(1)
  replies[0](Response.json({ detail: 'conflict' }, { status: 409 }))
  await first
  expect(Editor()).toMatchObject({ showForm: true, saving: false, dirty: true, form: { name: '草稿' } })
  const retry = submit()
  expect(replies).toHaveLength(2)
  replies[1](Response.json({ ...a, name: '草稿' }))
  await retry
  expect(Editor()).toMatchObject({ selectedId: a.id, showForm: false, saving: false, dirty: false })
})

it.each(['UID', 'Room', 'Username'])('keeps a duplicate %s error in the form without offering to replace the draft', async field => {
  const replies = delaySaves()
  Editor().openEdit(a)
  Editor().setForm(form => ({ ...form, id: '102' }))
  const save = submit()
  const detail = `${field} already exists`
  replies[0](Response.json({ detail }, { status: 409 }))
  await save
  expect(Editor()).toMatchObject({ saveError: detail, conflict: null, dirty: true, form: { id: '102' } })
  Editor().discard()
  expect(Editor()).toMatchObject({ saveError: '', dirty: false, form: { id: a.uid } })
})
