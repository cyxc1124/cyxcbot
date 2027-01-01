import { isValidElement } from 'react'
import type { ReactElement, ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  ApiClientError,
  getGroupStatusPolicy,
  getPrivateStatusPolicy,
  updateGroupStatusPolicy,
  updatePrivateStatusPolicy,
} from '../api/client'
import { StatusCheckPolicyTab } from './StatusCheckPolicyTab'

// Invoke the real JSX callbacks before rerendering to cover the synchronous save lock.
const hooks = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: 0,
  load: (() => Promise.resolve()) as () => Promise<void>,
  showToast: vi.fn(),
}))

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useEffect: vi.fn(),
  useState(initial: unknown) {
    const slots = hooks.slots
    const index = hooks.cursor++
    if (!(index in slots)) slots[index] = initial
    return [slots[index], (value: unknown) => { slots[index] = value }]
  },
  useRef(initial: unknown) {
    const index = hooks.cursor++
    if (!(index in hooks.slots)) hooks.slots[index] = { current: initial }
    return hooks.slots[index]
  },
  useCallback: <T,>(callback: T) => callback,
  useMemo: <T,>(factory: () => T) => factory(),
}))
vi.mock('../api/client', async (importOriginal) => ({
  ApiClientError: (await importOriginal<typeof import('../api/client')>()).ApiClientError,
  getGroupStatusPolicy: vi.fn(),
  getPrivateStatusPolicy: vi.fn(),
  updateGroupStatusPolicy: vi.fn(),
  updatePrivateStatusPolicy: vi.fn(),
}))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => hooks }))
vi.mock('../hooks/useLoadingOnKeyChange', async () => {
  const { useState } = await import('react')
  return { useLoadingOnKeyChange: () => useState(true) }
})
vi.mock('../hooks/useMountAsync', () => ({
  useMountAsync: (load: () => Promise<void>) => { hooks.load = load },
}))

type Button = ReactElement<{
  children?: ReactNode
  role?: string
  disabled?: boolean
  'aria-checked'?: boolean
  onClick: (event: { stopPropagation: () => void }) => void
}>

function buttons(node: ReactNode): Button[] {
  if (Array.isArray(node)) return node.flatMap(buttons)
  if (!isValidElement<Button['props']>(node)) return []
  if (typeof node.type === 'function') {
    return buttons((node.type as (props: Button['props']) => ReactNode)(node.props))
  }
  return [...(node.type === 'button' ? [node] : []), ...buttons(node.props.children)]
}

function click(button: Button) {
  button.props.onClick({ stopPropagation: vi.fn() })
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })
  return { promise, resolve, reject }
}

const display = { show_detailed: true, show_uptime: true, show_memory: true }
const groupPolicy = {
  revision: 3,
  restrict: true,
  enabled_group_ids: ['1001'],
  groups: ['1001', '1002', '1003'].map((id) => ({ group_id: id, group_name: id })),
  display,
  group_list_available: true,
}
const friendPolicy = {
  revision: 3,
  restrict: true,
  enabled_user_ids: ['1001'],
  users: ['1001', '1002', '1003'].map((id) => ({ user_id: id, nickname: id })),
  display,
  friend_list_available: true,
}

beforeEach(() => {
  vi.resetAllMocks()
  hooks.slots = []
  hooks.cursor = 0
  vi.mocked(getGroupStatusPolicy).mockResolvedValue(groupPolicy)
  vi.mocked(getPrivateStatusPolicy).mockResolvedValue(friendPolicy)
})

describe.each(['group', 'friend'] as const)('%s status policy saves', (scope) => {
  function render(renderScope: 'group' | 'friend' = scope) {
    hooks.cursor = 0
    const controls = buttons(StatusCheckPolicyTab({ scope: renderScope }))
    return {
      all: controls,
      switches: controls.filter((button) => button.props.role === 'switch'),
      enableAll: controls.find((button) => button.props.children === '全部启用')!,
    }
  }

  it.each(['row', 'all', 'display'] as const)(
    'serializes %s changes and resumes with the saved policy',
    async (operation) => {
      render()
      await hooks.load()
      const controls = render()
      const groupPending = deferred<typeof groupPolicy>()
      const friendPending = deferred<typeof friendPolicy>()
      vi.mocked(updateGroupStatusPolicy).mockReturnValue(groupPending.promise)
      vi.mocked(updatePrivateStatusPolicy).mockReturnValue(friendPending.promise)
      const update = scope === 'group' ? updateGroupStatusPolicy : updatePrivateStatusPolicy

      click(operation === 'row' ? controls.switches[4]
        : operation === 'all' ? controls.enableAll : controls.switches[0])
      // These callbacks still belong to the render before the save began.
      click(controls.switches[5])
      click(controls.enableAll)
      click(controls.switches[1])
      expect(update).toHaveBeenCalledTimes(1)
      if (operation === 'display') {
        expect(update).toHaveBeenCalledWith({ display: { show_detailed: false } })
      }
      expect(render().all.every((button) => button.props.disabled)).toBe(true)

      const saved = {
        revision: operation === 'display' ? 3 : 4,
        restrict: operation !== 'all',
        display: operation === 'display' ? { ...display, show_detailed: false } : display,
      }
      const savedIds = operation === 'row' ? ['1001', '1002']
        : operation === 'all' ? [] : ['1001']
      groupPending.resolve({ ...groupPolicy, ...saved, enabled_group_ids: savedIds })
      friendPending.resolve({ ...friendPolicy, ...saved, enabled_user_ids: savedIds })
      await Promise.all([groupPending.promise, friendPending.promise])

      await vi.waitFor(() => expect(render().switches.every((button) => !button.props.disabled)).toBe(true))
      const refreshed = render()
      click(refreshed.switches[5])
      expect(update).toHaveBeenCalledTimes(2)
      const nextIds = operation === 'row' ? []
        : operation === 'all' ? ['1001', '1002'] : ['1001', '1003']
      expect(update).toHaveBeenLastCalledWith(scope === 'group'
        ? { revision: saved.revision, restrict: operation !== 'row', enabled_group_ids: nextIds }
        : { revision: saved.revision, restrict: operation !== 'row', enabled_user_ids: nextIds })
      await Promise.all([groupPending.promise, friendPending.promise])
    },
  )

  it.each(['row', 'all', 'display'] as const)(
    'rolls back a failed %s save and releases all controls',
    async (operation) => {
      render()
      await hooks.load()
      const controls = render()
      const pending = deferred<never>()
      vi.mocked(updateGroupStatusPolicy).mockReturnValue(pending.promise)
      vi.mocked(updatePrivateStatusPolicy).mockReturnValue(pending.promise)
      const update = scope === 'group' ? updateGroupStatusPolicy : updatePrivateStatusPolicy

      click(operation === 'row' ? controls.switches[4]
        : operation === 'all' ? controls.enableAll : controls.switches[0])
      pending.reject(new Error('保存失败'))
      await pending.promise.catch(() => {})

      await vi.waitFor(() => expect(render().switches.every((button) => !button.props.disabled)).toBe(true))
      const restored = render()
      expect(restored.switches.map((button) => button.props['aria-checked']))
        .toEqual([true, true, true, true, false, false])
      expect(hooks.showToast).toHaveBeenCalledWith('error', '保存失败')
      click(restored.switches[4])
      expect(update).toHaveBeenCalledTimes(2)
      expect(update).toHaveBeenLastCalledWith(scope === 'group'
        ? { revision: 3, restrict: true, enabled_group_ids: ['1001', '1002'] }
        : { revision: 3, restrict: true, enabled_user_ids: ['1001', '1002'] })
      await pending.promise.catch(() => {})
    },
  )

  it.each([
    ['row', 'success'], ['all', 'success'], ['display', 'success'],
    ['row', 'failure'], ['all', 'failure'], ['display', 'failure'],
  ] as const)('waits for a %s save before loading a remounted tab after %s', async (operation, outcome) => {
    render()
    await hooks.load()
    const controls = render()
    const pending = deferred<typeof groupPolicy & typeof friendPolicy>()
    vi.mocked(updateGroupStatusPolicy).mockReturnValue(pending.promise)
    vi.mocked(updatePrivateStatusPolicy).mockReturnValue(pending.promise)
    const get = scope === 'group' ? getGroupStatusPolicy : getPrivateStatusPolicy
    const update = scope === 'group' ? updateGroupStatusPolicy : updatePrivateStatusPolicy
    click(operation === 'row' ? controls.switches[4]
      : operation === 'all' ? controls.enableAll : controls.switches[0])

    hooks.slots = []
    render()
    const remountLoad = hooks.load()
    const saved = outcome === 'failure' ? { restrict: true, display }
      : { restrict: operation !== 'all', display: operation === 'display'
        ? { ...display, show_detailed: false } : display }
    const savedIds = outcome === 'failure' ? ['1001']
      : operation === 'row' ? ['1001', '1002'] : operation === 'all' ? [] : ['1001']
    const savedGroup = { ...groupPolicy, ...saved, enabled_group_ids: savedIds }
    const savedFriend = { ...friendPolicy, ...saved, enabled_user_ids: savedIds }
    try {
      await Promise.resolve()
      expect(get).toHaveBeenCalledTimes(1)
      expect(render().all).toHaveLength(0)
      expect(update).toHaveBeenCalledTimes(1)
    } finally {
      vi.mocked(getGroupStatusPolicy).mockResolvedValue(savedGroup)
      vi.mocked(getPrivateStatusPolicy).mockResolvedValue(savedFriend)
      if (outcome === 'failure') pending.reject(new Error('保存失败'))
      else pending.resolve({ ...savedGroup, ...savedFriend })
      await remountLoad
    }

    expect(get).toHaveBeenCalledTimes(2)
    const remounted = render()
    expect(remounted.switches.map((button) => button.props['aria-checked']))
      .toEqual([
        saved.display.show_detailed, true, true,
        !saved.restrict || savedIds.includes('1001'),
        !saved.restrict || savedIds.includes('1002'),
        !saved.restrict,
      ])
    click(remounted.switches[5])
    expect(update).toHaveBeenCalledTimes(2)
    const nextIds = outcome === 'failure' || operation === 'display' ? ['1001', '1003']
      : operation === 'all' ? ['1001', '1002'] : []
    expect(update).toHaveBeenLastCalledWith(scope === 'group'
      ? { revision: 3, restrict: nextIds.length !== 0, enabled_group_ids: nextIds }
      : { revision: 3, restrict: nextIds.length !== 0, enabled_user_ids: nextIds })
    await pending.promise.catch(() => {})
  })

  it('reloads the new allowlist on a conflict without retrying the stale edit', async () => {
    render()
    await hooks.load()
    const update = scope === 'group' ? updateGroupStatusPolicy : updatePrivateStatusPolicy
    const conflict = new ApiClientError('状态查询权限已变更，请核对最新权限后重试', 409)
    vi.mocked(updateGroupStatusPolicy).mockRejectedValueOnce(conflict)
    vi.mocked(updatePrivateStatusPolicy).mockRejectedValueOnce(conflict)
    vi.mocked(getGroupStatusPolicy).mockResolvedValue({ ...groupPolicy, revision: 4, enabled_group_ids: [] })
    vi.mocked(getPrivateStatusPolicy).mockResolvedValue({ ...friendPolicy, revision: 4, enabled_user_ids: [] })

    click(render().enableAll)
    expect(update).toHaveBeenCalledWith(expect.objectContaining({ revision: 3, restrict: false }))
    await vi.waitFor(() => expect(render().switches[3].props['aria-checked']).toBe(false))
    expect(hooks.showToast).toHaveBeenCalledWith('error', conflict.message)
    expect(update).toHaveBeenCalledTimes(1)
  })

  it('waits for an old save when navigating to the other status policy scope', async () => {
    render()
    await hooks.load()
    const pending = deferred<typeof groupPolicy & typeof friendPolicy>()
    vi.mocked(updateGroupStatusPolicy).mockReturnValue(pending.promise)
    vi.mocked(updatePrivateStatusPolicy).mockReturnValue(pending.promise)
    click(render().switches[0])
    const nextScope = scope === 'group' ? 'friend' : 'group'
    const nextGet = scope === 'group' ? getPrivateStatusPolicy : getGroupStatusPolicy

    hooks.slots = []
    render(nextScope)
    const remountLoad = hooks.load()
    try {
      await Promise.resolve()
      expect(nextGet).not.toHaveBeenCalled()
      expect(render(nextScope).all).toHaveLength(0)
    } finally {
      const savedDisplay = { ...display, show_detailed: false }
      vi.mocked(getGroupStatusPolicy).mockResolvedValue({ ...groupPolicy, display: savedDisplay })
      vi.mocked(getPrivateStatusPolicy).mockResolvedValue({ ...friendPolicy, display: savedDisplay })
      pending.resolve({ ...groupPolicy, ...friendPolicy, display: savedDisplay })
      await remountLoad
    }
    expect(nextGet).toHaveBeenCalledTimes(1)
    expect(render(nextScope).switches[0].props['aria-checked']).toBe(false)
  })
})
