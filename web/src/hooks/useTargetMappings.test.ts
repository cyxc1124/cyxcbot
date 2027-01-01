import type { FormEvent } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { getDynamicMonitorStatus, getLiveMonitorStatus, getXMonitorStatus } from '../api/client'
import { useMonitorActions } from './useMonitorActions'
import { useTargetMappings } from './useTargetMappings'

const hooks = vi.hoisted(() => ({
  state: [] as unknown[],
  index: 0,
  showToast: vi.fn(),
  beginRender() { this.index = 0 },
}))
vi.mock('react', () => ({
  useCallback: (callback: unknown) => callback,
  useEffect: vi.fn(),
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
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: hooks.showToast }) }))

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
  hooks.showToast.mockClear()
  vi.unstubAllGlobals()
})

it.each([
  ['dynamic', 'create', 'POST', '订阅已创建'],
  ['live', 'edit', 'PATCH', '订阅已更新'],
  ['x', 'toggle', 'PATCH', '状态已更新'],
  ['x', 'profile', 'POST', '用户资料已更新'],
  ['dynamic', 'delete', 'DELETE', '订阅已删除'],
] as const)('keeps %s %s results when only the monitor refresh fails', async (type, action, method, completed) => {
  const getStatus = { dynamic: getDynamicMonitorStatus, live: getLiveMonitorStatus, x: getXMonitorStatus }[type]
  function Page() {
    hooks.beginRender()
    const monitor = useMonitorActions(getStatus, vi.fn())
    const mappings = useTargetMappings({ type, onTargetsChanged: monitor.onTargetsChanged })
    return { ...monitor, ...mappings }
  }

  const target = { ...a, username: 'old', x_user_id: '123', room_id: '101' }
  const saved = { ...target, enabled: action !== 'toggle', name: '新版', updated_at: '2026-12-02T00:00:00Z' }
  const items = action === 'delete' ? [] : [saved]
  const writes: string[] = []
  let lists = 0
  let statuses = 0
  vi.stubGlobal('fetch', (url: string, options: RequestInit) => {
    if (options.method) {
      writes.push(options.method)
      return action === 'delete' ? new Response(null, { status: 204 }) : Response.json(saved)
    }
    if (url === `/api/v1/${type}-targets`) {
      lists++
      return Response.json(items)
    }
    if (url === `/api/v1/monitors/${type}`) {
      statuses++
      return statuses === 1 ? Response.json({}, { status: 503 }) : Response.json({ poll_schedule: null })
    }
    return Response.json({})
  })

  if (action === 'create' || action === 'edit') {
    if (action === 'create') Page().openCreate()
    else Page().openEdit(target)
    Page().setForm(form => ({ ...form, name: saved.name, id: '101', group_ids: target.group_ids }))
    await Page().handleSubmit({ preventDefault: vi.fn() } as unknown as FormEvent)
  } else if (action === 'toggle') {
    await Page().toggleEnabled(target, false)
  } else if (action === 'profile') {
    await Page().refreshProfile(target)
  } else {
    Page().requestDelete(target)
    await Page().handleDelete()
  }
  expect(Page()).toMatchObject({ targets: items, saving: false, showForm: false, error: '', pendingDelete: null })
  expect(Page().statusError).toContain(`${completed}，监控状态刷新失败`)
  Page().retryStatus?.()
  await vi.waitFor(() => expect(Page().statusError).toBe(''))
  expect({ writes, lists, statuses }).toEqual({ writes: [method], lists: 1, statuses: 2 })
  expect(hooks.showToast).not.toHaveBeenCalled()
})

it('retains the completed write and its receipt through repeated list failures', async () => {
  const saved = { ...a, name: '新版', updated_at: '2026-12-02T00:00:00Z' }
  const writes: string[] = []
  let reads = 0
  vi.stubGlobal('fetch', (url: string, options: RequestInit) => {
    if (options.method) {
      writes.push(options.method)
      return Response.json(saved)
    }
    if (url !== '/api/v1/dynamic-targets') return Response.json({})
    reads++
    return reads < 3 ? Response.json({ detail: `读取失败 ${reads}` }, { status: 500 }) : Response.json([saved])
  })
  Editor().openEdit(a)
  Editor().setForm(form => ({ ...form, name: saved.name }))
  await submit()
  expect(Editor().error).toBe('订阅已更新，订阅列表刷新失败。读取失败 1')
  Editor().retryLoad()
  await vi.waitFor(() => expect(Editor().error).toBe('订阅已更新，订阅列表刷新失败。读取失败 2'))
  expect(Editor().selectedTarget).toEqual(saved)
  Editor().retryLoad()
  await vi.waitFor(() => expect(Editor().error).toBe(''))
  expect({ reads, writes }).toEqual({ reads: 3, writes: ['PATCH'] })
  expect(hooks.showToast).not.toHaveBeenCalled()
})

it('removes the previous retry while refreshing a more recent write', async () => {
  let finish!: (response: Response) => void
  let reads = 0
  vi.stubGlobal('fetch', (url: string, options: RequestInit) => {
    if (options.method) return Response.json(a)
    if (url !== '/api/v1/dynamic-targets') return Response.json({})
    if (++reads === 1) return Response.json({}, { status: 503 })
    return new Promise<Response>(resolve => { finish = resolve })
  })
  await Editor().toggleEnabled(a, false)
  expect(Editor().error).toContain('状态已更新')
  const writing = Editor().toggleAtAll(a, true)
  await vi.waitFor(() => expect(reads).toBe(2))
  expect(Editor().error).toBe('')
  finish(Response.json({}, { status: 503 }))
  await writing
  expect(Editor().error).toContain('@全体 设置已更新，订阅列表刷新失败')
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
