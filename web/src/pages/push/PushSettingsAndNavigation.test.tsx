import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ApiClientError, cancelPushSettingsCommand, getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings, PushSettingsValues, PushSettingsUpdate } from '../../api/types'
import { Layout } from '../../components/Layout'
import { PushSettingsPage } from './PushSettingsPage'
import { isSynced, usePushSettingsEditor } from './usePushSettingsEditor'
import { renderToStaticMarkup } from 'react-dom/server'

const hooks = vi.hoisted(() => ({
  state: [] as unknown[],
  account: 0,
  detach: () => {},
  effects: false,
  index: 0,
  beginRender() { this.index = 0 },
  data: undefined as PushSettings | undefined,
  error: undefined as unknown,
  isPending: false,
  showToast: vi.fn(),
  pathname: '/',
}))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useCallback: (callback: unknown) => callback,
  useRef: (current: unknown) => hooks.state[hooks.index++] ??= { current },
  useEffect: (setup: () => () => void) => { if (hooks.effects) hooks.detach = setup() },
  useSyncExternalStore: (_subscribe: unknown, read: () => unknown) => read(),
  useState(initial: unknown) {
    const state = hooks.state
    const index = hooks.index++
    if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial
    return [state[index], (value: unknown) => {
      state[index] = typeof value === 'function' ? value(state[index]) : value
    }]
  },
}))
vi.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({
    setQueryData: (_key: string[], data: PushSettings) => { hooks.data = data },
  }),
  useQuery: ({ queryKey, queryFn }: {
    queryKey: readonly unknown[]
    queryFn: (ctx: { signal: AbortSignal }) => Promise<PushSettings>
  }) => {
    // A new query key cannot reuse an earlier snapshot. Tests provide the next
    // response via hooks.data or by explicitly retrying a failed read.
    const slot = hooks.index++
    const key = JSON.stringify(queryKey)
    if (slot in hooks.state && hooks.state[slot] !== key) {
      hooks.data = undefined
      hooks.error = undefined
    }
    hooks.state[slot] = key
    return {
      data: hooks.data, isError: !!hooks.error, error: hooks.error,
      refetch: async () => {
        try {
          hooks.data = await queryFn({ signal: new AbortController().signal })
          hooks.error = undefined
          return { data: hooks.data }
        } catch (error) {
          hooks.error = error
          return { isError: true }
        }
      },
    }
  },
  useMutation: ({ mutationFn }: { mutationFn: typeof updatePushSettings }) => ({
    isPending: hooks.isPending,
    mutateAsync: async (command: PushSettingsUpdate) => {
      hooks.isPending = true
      try {
        return await mutationFn(command)
      } finally {
        hooks.isPending = false
      }
    },
  }),
}))
vi.mock('../../api/client', () => ({
  ApiClientError: class extends Error {
    status: number
    code?: string
    constructor(message: string, status: number, code?: string) { super(message); this.status = status; this.code = code }
  },
  cancelPushSettingsCommand: vi.fn(),
  getPushSettings: vi.fn(),
  updatePushSettings: vi.fn(),
}))
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast: hooks.showToast }) }))
vi.mock('../../contexts/AuthContext', () => ({ useAuth: () => ({ user: { is_admin: true, username: String(hooks.account) } }) }))
vi.mock('../../contexts/SidebarContext', () => ({
  useSidebar: () => ({ navCollapsed: false, setNavCollapsed: vi.fn() }),
}))
vi.mock('react-router-dom', () => ({
  NavLink: () => null,
  useLocation: () => ({ pathname: hooks.pathname }),
}))

const interval = 'push_target_interval_seconds'
const timeout = 'dynamic_online_push_timeout_minutes'
const rate = 'push_auto_rate_limit_enabled'
const initial = { [interval]: 2, [timeout]: 90, [rate]: false }

function snapshot(changes: Partial<PushSettingsValues> = {}, version = 1): PushSettings {
  const values = { ...initial, ...changes }
  return {
    ...values, push_effective: values, push_version: version, push_effective_version: version, push_synced: true,
  }
}

function success(command: PushSettingsUpdate, changes: Partial<PushSettingsValues>) {
  return { ...snapshot(changes, 2), push_applied: true, command_id: command.command_id }
}

const cancel = vi.mocked(cancelPushSettingsCommand)
const write = vi.mocked(updatePushSettings)
const read = vi.mocked(getPushSettings)
const commandId = expect.stringMatching(/^[a-f0-9]{32}$/)

beforeEach(() => {
  vi.resetAllMocks()
  hooks.account++
  hooks.effects = false
  hooks.state = []
  hooks.beginRender()
  hooks.pathname = '/'
  hooks.data = snapshot()
  hooks.error = undefined
  hooks.isPending = false
  read.mockResolvedValue(snapshot())
  write.mockImplementation(async command => {
    return success(command, {
      [interval]: command[interval] ?? hooks.data?.[interval] ?? initial[interval],
      [rate]: command[rate] ?? hooks.data?.[rate] ?? initial[rate],
      [timeout]: command[timeout] ?? hooks.data?.[timeout] ?? initial[timeout],
    })
  })
})

afterEach(() => { vi.unstubAllGlobals() })

function Form() {
  hooks.beginRender()
  return usePushSettingsEditor()
}

function page() {
  hooks.beginRender()
  return renderToStaticMarkup(<PushSettingsPage />)
}

it('guards unsubmitted edits without trapping a recoverable pending command', async () => {
  expect(Form().dirty).toBe(false)
  Form().setTimeout('0')
  expect(Form().dirty).toBe(true)
  Form().setTimeout('90')
  expect(Form().dirty).toBe(false)
  Form().setTimeout('0')
  write.mockRejectedValueOnce(new Error('504'))
  await Form().save()
  expect(Form().pending).toBeDefined()
  expect(Form().dirty).toBe(false)
  Form().setInterval('8')
  expect(Form().dirty).toBe(true)
  Form().setInterval('2')
  expect(Form().dirty).toBe(false)
  Form().setTimeout('')
  expect(Form().dirty).toBe(true)
})

it('does not offer default values when reading fails', async () => {
  hooks.data = undefined
  hooks.error = new Error('加载失败')
  expect(page()).toContain('加载失败')
  expect(page()).not.toContain('保存设置')
  await Form().verify()
  expect(read).toHaveBeenCalledWith(expect.any(AbortSignal))
  expect(page()).toContain('保存设置')
})

it('patches only changed fields and adopts unrelated changes made by another admin', async () => {
  write.mockImplementationOnce(async command => success(command, { [interval]: 3600, [rate]: true, [timeout]: 10080 }))
  Form().setTimeout('10080')
  await Form().save()
  expect(write).toHaveBeenCalledExactlyOnceWith({ [timeout]: 10080, expected: { [timeout]: 90 }, command_id: commandId })
  expect(Form().intervalRaw).toBe('3600')
  expect(Form().autoRateLimit).toBe(true)
  await Form().save()
  expect(write).toHaveBeenCalledOnce()
  Form().setRate(false)
  Form().setTimeout('0')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({
    [rate]: false, [timeout]: 0, expected: { [rate]: true, [timeout]: 10080 }, command_id: commandId,
  })
})

it('validates before saving and skips reverted edits and equivalent numbers', async () => {
  Form().setInterval('0')
  await Form().save()
  expect(Form().error).toContain('1–3600')
  Form().setInterval('02')
  Form().setRate(true)
  Form().setRate(false)
  await Form().save()
  expect(Form().error).toBeFalsy()
  expect(hooks.showToast).toHaveBeenCalledWith('info', expect.any(String))
  expect(write).not.toHaveBeenCalled()
})

it.each([500, 503, 504])('reuses exactly the same command after %s, even if already committed', async status => {
  write.mockRejectedValueOnce(new ApiClientError('保存失败', status))
  Form().setRate(true)
  await Form().save()
  expect(page()).toContain('上次保存结果尚未核实')
  expect(Form().autoRateLimit).toBe(true)
  write.mockImplementationOnce(async command => ({ ...success(command, { [rate]: true }), replayed: true }))
  await Form().save()
  expect(write).toHaveBeenCalledTimes(2)
  expect(write.mock.calls[1][0]).toBe(write.mock.calls[0][0])
  expect(Form().pending).toBeUndefined()
  expect(hooks.showToast).toHaveBeenCalledWith('success', expect.any(String))
})

function resolved(current: PushSettings, cancelled: boolean) {
  return {
    ...current,
    command_id: write.mock.calls[0][0].command_id,
    command_version: cancelled ? null : 2,
    cancelled,
  }
}

it.each([true, false])('keeps a reverted toggle until a definitive receipt, committed=%s', async committed => {
  write.mockRejectedValueOnce(new Error('504'))
  Form().setRate(true)
  await Form().save()
  Form().setRate(false)
  read.mockRejectedValueOnce(new Error('读取失败'))
  await Form().verify()
  expect(page()).toContain('上次保存结果尚未核实')
  expect(Form().loadError).toBe('读取失败')
  Form().setTimeout('17')
  const current = snapshot({ [rate]: committed, [interval]: 29 }, 3)
  read.mockResolvedValueOnce(current)
  await Form().verify()
  expect(Form().pending).toBeDefined()
  expect(page()).toContain('撤销未执行的请求并核实')
  cancel.mockResolvedValueOnce(resolved(current, !committed))
  await Form().save()
  expect(cancel).toHaveBeenCalledExactlyOnceWith(write.mock.calls[0][0])
  expect(Form().pending).toBeUndefined()
  expect(write).toHaveBeenCalledOnce()
  expect(Form().autoRateLimit).toBe(false)
  expect(Form().intervalRaw).toBe('29')
  expect(Form().conflict).toBe(committed ? 'confirm' : undefined)
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({
    [timeout]: 17, ...(committed && { [rate]: false }),
    expected: { [timeout]: 90, ...(committed && { [rate]: true }) }, command_id: commandId,
  })
})

it('keeps late edits and adopts verified fields when the next patch also loses its reply', async () => {
  write.mockRejectedValue(new Error('504'))
  Form().setRate(true)
  await Form().save()
  cancel.mockResolvedValueOnce(resolved(snapshot({ [rate]: true }, 2), false))
  const verifying = Form().cancel()
  Form().setTimeout('20')
  await verifying
  expect(Form().timeoutRaw).toBe('20')
  expect(Form().pending).toBeUndefined()
  expect(write).toHaveBeenCalledOnce()
  await Form().save()
  const second = write.mock.calls[1][0]
  expect(second).toEqual({ [timeout]: 20, expected: { [timeout]: 90 }, command_id: commandId })
  cancel.mockResolvedValueOnce({ ...snapshot({ [rate]: true, [timeout]: 20 }, 3),
    command_id: second.command_id, command_version: 3, cancelled: false })
  Form().setRate(false)
  await Form().save()
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [rate]: false, expected: { [rate]: true }, command_id: commandId })
})

it.each([409, 504])('retains the original command on cancellation error %s or misleading reads', async status => {
  write.mockRejectedValueOnce(new Error('504'))
  Form().setTimeout('0')
  await Form().save()
  const original = write.mock.calls[0][0]
  Form().setTimeout('90')
  Form().setInterval('8')
  cancel.mockRejectedValueOnce(new ApiClientError('撤销失败', status))
  await Form().save()
  expect(page()).toContain('重试撤销并核实')
  read.mockResolvedValueOnce(snapshot({ [timeout]: 0 }, 2))
  await Form().verify()
  await Form().verify()
  Form().discard()
  expect(Form().pending).toBe(original)
  expect(Form().intervalRaw).toBe('8')
  expect(Form().timeoutRaw).toBe('90')
  cancel.mockResolvedValueOnce({ ...resolved(snapshot(), true), command_id: 'other' })
  await Form().save()
  expect(Form().pending).toBe(original)
  cancel.mockResolvedValueOnce(resolved(snapshot(), true))
  await Form().save()
  expect(Form().pending).toBeUndefined()
  expect(cancel.mock.calls.map(call => call[0])).toEqual([original, original, original])
  expect(write).toHaveBeenCalledOnce()
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 8, expected: { [interval]: 2 }, command_id: commandId })
  expect(write.mock.calls[1][0].command_id).not.toBe(original.command_id)
  expect(Form().timeoutRaw).toBe('90')
})

it('keeps an unresolved identity after a rejected retry and requires confirmation for a concurrent edit', async () => {
  write.mockRejectedValueOnce(new Error('504')).mockRejectedValueOnce(new ApiClientError('冲突', 409))
  Form().setTimeout('0')
  await Form().save()
  await Form().save()
  expect(Form().pending).toBe(write.mock.calls[0][0])
  Form().setTimeout('90')
  Form().setInterval('8')
  cancel.mockResolvedValueOnce(resolved(snapshot({ [interval]: 3 }, 2), true))
  await Form().save()
  expect(Form().conflict).toBe('confirm')
  expect(Form().intervalRaw).toBe('8')
  expect(write).toHaveBeenCalledTimes(2)
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 8, expected: { [interval]: 3 }, command_id: commandId })
})

it.each([false, true])('isolates remounted drafts from a detached PATCH, older response=%s', async older => {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  Form().setInterval('8')
  hooks.effects = true
  const first = Form().save()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  const current = older ? snapshot({ [timeout]: 0, [interval]: 8 }, 3) : snapshot()
  hooks.data = current
  Form().setTimeout('5')
  expect(Form().pending).toBe(write.mock.calls[0][0])
  finish(success(write.mock.calls[0][0], { [timeout]: older ? 90 : 0, [interval]: 8 }))
  await first
  expect(Form().saved).toBeUndefined()
  expect(Form().pending).toBeUndefined()
  expect(page()).toContain('上次保存结果尚未核实')
  hooks.data = older ? current : snapshot({ [timeout]: 0, [interval]: 8 }, 2)
  expect(Form().timeoutRaw).toBe('5')
  expect(Form().intervalRaw).toBe('8')
  expect(hooks.showToast).not.toHaveBeenCalled()
  expect(Form().conflict).toBe(older ? undefined : 'confirm')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 5, expected: { [timeout]: 0 }, command_id: commandId })
})

it('keeps a remounted cancellation retry isolated from a late write response', async () => {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  Form().setTimeout('0')
  hooks.effects = true
  const first = Form().save()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  Form().setInterval('8')
  cancel.mockRejectedValueOnce(new Error('504'))
  await Form().save()
  finish(success(write.mock.calls[0][0], { [timeout]: 0 }))
  await first
  expect(Form().cancelling).toBe(true)
  cancel.mockResolvedValueOnce(resolved(snapshot({ [timeout]: 0 }, 2), false))
  await Form().save()
  expect(Form().pending).toBeUndefined()
  expect(Form().intervalRaw).toBe('8')
  expect(Form().timeoutRaw).toBe('0')
  expect(hooks.showToast).not.toHaveBeenCalledWith('success', expect.any(String))
})

it('does not verify a failed or incomplete reload against the old in-memory value', async () => {
  write.mockRejectedValueOnce(new ApiClientError('重载失败', 503))
  Form().setTimeout('0')
  await Form().save()
  Form().setTimeout('90')
  cancel.mockResolvedValueOnce(resolved({ ...snapshot({ [timeout]: 0 }, 2), push_effective: initial, push_effective_version: 1, push_synced: false }, false))
  await Form().save()
  expect(page()).toContain('已保存设置尚未同步')
  expect(page()).toContain('确认覆盖并保存')
  expect(Form().timeoutRaw).toBe('90')
  expect(hooks.showToast).not.toHaveBeenCalledWith('success', expect.any(String))
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 90, expected: { [timeout]: 0 }, command_id: commandId })
  expect(write.mock.calls[1][0].command_id).not.toBe(write.mock.calls[0][0].command_id)
})

it('allows reverting after a 200 response that still reports an incomplete reload', async () => {
  write.mockImplementationOnce(async command => ({
    ...success(command, { [timeout]: 0 }), push_synced: false, push_applied: false,
  }))
  Form().setTimeout('0')
  await Form().save()
  Form().setTimeout('90')
  cancel.mockResolvedValueOnce(resolved({ ...snapshot({ [timeout]: 0 }, 2), push_synced: false }, false))
  await Form().save()
  expect(Form().conflict).toBe('confirm')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 90, expected: { [timeout]: 0 }, command_id: commandId })
})

it('conditionally reloads persisted values without applying or losing the draft', async () => {
  hooks.data = { ...snapshot(), push_synced: false }
  Form().setTimeout('12')
  expect(page()).toContain('重新加载已保存设置')
  await Form().reload()
  expect(write).toHaveBeenCalledExactlyOnceWith({
    ...initial, expected: initial, expected_version: 1, command_id: commandId,
  })
  expect(Form().timeoutRaw).toBe('12')
  expect(page()).not.toContain('尚未同步')
})

it('clears the conflict when another admin has saved the entire draft', async () => {
  write.mockRejectedValueOnce(new ApiClientError('已变化', 409))
  Form().setInterval('24')
  await Form().save()
  expect(Form().conflict).toBe('read')
  read.mockResolvedValueOnce(snapshot({ [interval]: 24 }, 2))
  await Form().verify()
  expect(Form().intervalRaw).toBe('24')
  expect(Form().conflict).toBeUndefined()
  expect(page()).not.toContain('确认覆盖并保存')
  await Form().save()
  expect(write).toHaveBeenCalledOnce()
})

it('requires a fresh read and explicit confirmation after 409', async () => {
  write.mockRejectedValueOnce(new ApiClientError('已变化', 409))
  Form().setTimeout('5')
  await Form().save()
  expect(page()).toContain('设置冲突')
  await Form().save()
  expect(write).toHaveBeenCalledOnce()
  read.mockResolvedValueOnce(snapshot({ [timeout]: 0 }))
  await Form().verify()
  expect(Form().timeoutRaw).toBe('5')
  expect(Form().conflict).toBe('confirm')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 5, expected: { [timeout]: 0 }, command_id: commandId })
})

it('never silently rewrites a later admin change on a replay, even if push_applied is true', async () => {
  Form().setTimeout('5')
  write.mockRejectedValueOnce(new Error('504'))
  await Form().save()
  write.mockImplementationOnce(async command => ({ ...success(command, { [timeout]: 0 }), replayed: true }))
  await Form().save()
  expect(write).toHaveBeenCalledTimes(2)
  expect(Form().conflict).toBe('confirm')
  expect(Form().timeoutRaw).toBe('5')
  expect(hooks.showToast).not.toHaveBeenCalled()
  Form().discard()
  expect(Form().timeoutRaw).toBe('0')
})

it.each([
  { push_applied: false }, { command_id: 'other' }, { push_synced: false },
  { push_effective_version: 1 }, { push_effective: initial },
])('rejects inconsistent acknowledgments %o', async overrides => {
  write.mockImplementationOnce(async command => ({ ...success(command, { [timeout]: 5 }), ...overrides }))
  Form().setTimeout('5')
  await Form().save()
  expect(hooks.showToast).not.toHaveBeenCalled()
  expect(Form().pending).toBeDefined()
  expect(Form().timeoutRaw).toBe('5')
  expect(isSynced({ ...snapshot(), push_effective_version: null })).toBe(false)
})

it('locks during submit and preserves edits that arrive after submission', async () => {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  Form().setInterval('60')
  const request = Form().save()
  expect(Form().busy).toBe(true)
  await Form().save()
  expect(write).toHaveBeenCalledOnce()
  Form().setInterval('120')
  finish(success(write.mock.calls[0][0], { [interval]: 60 }))
  await request
  expect(Form().busy).toBe(false)
  expect(Form().intervalRaw).toBe('120')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 120, expected: { [interval]: 60 }, command_id: commandId })
})

it('closes the mobile menu when the dashboard navigates to the queue without a sidebar click', () => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn() })
  function layout() {
    hooks.beginRender()
    const [overlay, , content] = Layout().props.children
    const header = content.props.children[0]
    const menu = header.props.children[0].props.children.find(
      (item: { props?: { 'aria-controls'?: string } }) => item?.props?.['aria-controls'] === 'app-navigation',
    )
    expect(menu.props['aria-label']).toBe('菜单')
    return { overlay, menu: menu.props }
  }
  layout().menu.onClick()
  expect(layout().overlay.props['aria-label']).toBe('关闭侧边栏')
  expect(layout().menu['aria-expanded']).toBe(true)
  hooks.pathname = '/push/queue'
  layout()
  expect(layout().overlay).toBeFalsy()
  expect(layout().menu['aria-expanded']).toBe(false)
})

it('does not silently drop an explicit revert during a detached save of the same field', async () => {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  Form().setTimeout('0')
  hooks.effects = true
  const first = Form().save()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  Form().setTimeout('90')
  Form().setInterval('8')
  finish(success(write.mock.calls[0][0], { [timeout]: 0 }))
  await first
  expect(Form().rechecking).toBe(true)
  hooks.error = new Error('核实失败')
  expect(page()).toContain('上次保存结果尚未核实')
  expect(page()).toContain('核实失败')
  await Form().save()
  expect(write).toHaveBeenCalledOnce()
  read.mockResolvedValueOnce(snapshot({ [timeout]: 0 }, 2))
  await Form().verify()
  expect(Form().conflict).toBe('confirm')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({
    [timeout]: 90, [interval]: 8, expected: { [timeout]: 0, [interval]: 2 }, command_id: commandId,
  })
})

it('recovers a lost cancellation receipt in the same tab for the issuing administrator only', async () => {
  const command = { [timeout]: 0, expected: { [timeout]: 90 }, command_id: 'b'.repeat(32) }
  const key = 'cyxcbot_push_settings_' + hooks.account
  const removeItem = vi.fn()
  vi.stubGlobal('sessionStorage', {
    getItem: (name: string) => name === key ? JSON.stringify({ command, cancelling: true }) : null,
    setItem: vi.fn(), removeItem,
  })
  expect(Form().cancelling).toBe(true)
  hooks.account += 100
  expect(Form().pending).toBeUndefined()
  hooks.account -= 100
  cancel.mockResolvedValueOnce({ ...snapshot(), command_id: command.command_id, command_version: null, cancelled: true })
  await Form().save()
  expect(cancel).toHaveBeenCalledExactlyOnceWith(command)
  expect(write).not.toHaveBeenCalled()
  expect(removeItem).toHaveBeenCalledWith(key)
})

it('rechecks the baseline before an explicit restore entered after a detached save', async () => {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  Form().setTimeout('0')
  hooks.effects = true
  const first = Form().save()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  expect(Form().timeoutRaw).toBe('0')
  finish(success(write.mock.calls[0][0], { [timeout]: 0 }))
  await first
  expect(Form().saved).toBeUndefined()
  expect(page()).toContain('上次保存结果尚未核实')
  hooks.data = snapshot({ [timeout]: 0 }, 2)
  expect(Form().timeoutRaw).toBe('0')
  expect(page()).not.toContain('上次保存结果尚未核实')
  Form().setTimeout('91')
  Form().setTimeout('90')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 90, expected: { [timeout]: 0 }, command_id: commandId })
  Form().setInterval('9')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 9, expected: { [interval]: 2 }, command_id: commandId })
})

it('rechecks a detached cancellation and preserves conflicts with a later admin update', async () => {
  write.mockRejectedValueOnce(new Error('保存超时'))
  Form().setTimeout('0')
  await Form().save()
  let finish!: (value: ReturnType<typeof resolved>) => void
  cancel.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  hooks.effects = true
  const first = Form().cancel()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  Form().setInterval('5')
  finish(resolved(snapshot({ [timeout]: 0 }, 2), false))
  await first
  expect(Form().saved).toBeUndefined()
  hooks.data = snapshot({ [timeout]: 0, [interval]: 12 }, 3)
  expect(Form().timeoutRaw).toBe('0')
  expect(Form().intervalRaw).toBe('5')
  expect(Form().conflict).toBe('confirm')
  expect(write).toHaveBeenCalledOnce()
  Form().discard()
  expect(Form().intervalRaw).toBe('12')
  await Form().save()
  expect(write).toHaveBeenCalledOnce()
})

it('retires a matching remounted draft so a later verify adopts another admin’s rollback', async () => {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  Form().setTimeout('0')
  hooks.effects = true
  const first = Form().save()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  Form().setTimeout('0')
  finish(success(write.mock.calls[0][0], { [timeout]: 0 }))
  await first
  expect(Form().rechecking).toBe(true)
  hooks.data = snapshot({ [timeout]: 0 }, 2)
  expect(Form().timeoutRaw).toBe('0')
  read.mockResolvedValueOnce(snapshot({ [timeout]: 90 }, 3))
  await Form().verify()
  Form().setInterval('7')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 7, expected: { [interval]: 2 }, command_id: commandId })
  expect(Form().timeoutRaw).toBe('90')
})

it.each([false, true])('restores the submitted draft on remount, superseded=%s', async superseded => {
  write.mockRejectedValueOnce(new ApiClientError('没有回包', 504))
  Form().setInterval('42')
  await Form().save()
  const command = write.mock.calls[0][0]
  hooks.state = []
  hooks.data = superseded ? snapshot({ [interval]: 77 }, 3) : snapshot()
  expect(Form().intervalRaw).toBe('42')
  expect(Form().saved?.[interval]).toBe(superseded ? 77 : 2)
  expect(Form().retry).toBe(true)

  if (superseded) write.mockResolvedValueOnce({
    ...hooks.data, command_id: command.command_id, command_version: 2, replayed: true, push_applied: false,
  })
  await Form().save()
  expect(write.mock.calls[1][0]).toBe(command)
  expect(Form().pending).toBeUndefined()
  expect(Form().intervalRaw).toBe('42')
  if (superseded) {
    expect(Form().conflict).toBe('confirm')
    await Form().save()
    expect(write).toHaveBeenLastCalledWith({ [interval]: 42, expected: { [interval]: 77 }, command_id: commandId })
    expect(write.mock.calls[2][0].command_id).not.toBe(command.command_id)
  }
})

it('keeps the submitted draft when a retry returns a durable rejection', async () => {
  write.mockRejectedValueOnce(new Error('没有回包'))
    .mockRejectedValueOnce(new ApiClientError('版本冲突', 409, 'push_settings_rejected'))
  Form().setInterval('42')
  await Form().save()
  hooks.state = []
  hooks.data = snapshot({ [interval]: 77 }, 3)
  await Form().save()
  expect(Form().pending).toBeUndefined()
  expect(Form().conflict).toBe('read')
  expect(Form().intervalRaw).toBe('42')
  read.mockResolvedValueOnce(hooks.data)
  await Form().verify()
  expect(Form().conflict).toBe('confirm')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 42, expected: { [interval]: 77 }, command_id: commandId })
  expect(write.mock.calls[2][0].command_id).not.toBe(write.mock.calls[0][0].command_id)
})

function remountDuringSave() {
  let finish!: (value: PushSettings) => void
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  hooks.data = snapshot({ [interval]: 15 }, 0)
  Form().setInterval('24')
  hooks.effects = true
  const first = Form().save()
  hooks.detach()
  hooks.state = []
  hooks.isPending = false
  hooks.data = snapshot({ [interval]: 24 }, 1)
  const command = write.mock.calls[0][0]
  expect(Form().pending).toBe(command)
  return async (latest: number) => {
    finish({ ...snapshot({ [interval]: 24 }, 1), command_id: command.command_id, command_version: 1, push_applied: true })
    await first
    expect(Form().rechecking).toBe(true)
    hooks.data = snapshot({ [interval]: latest }, 2)
    expect(Form().rechecking).toBe(false)
  }
}

it.each([15, 34, 24])('drops the acknowledged field when a later administrator saved %i', async latest => {
  const acknowledge = remountDuringSave()
  Form().setTimeout('5')
  await acknowledge(latest)
  expect(Form().intervalRaw).toBe(String(latest))
  expect(Form().timeoutRaw).toBe('5')
  expect(Form().conflict).toBeUndefined()
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 5, expected: { [timeout]: 90 }, command_id: commandId })
})

it.each([15, 34, 24])('compares later edits with the value read on remount, latest=%i', async latest => {
  const acknowledge = remountDuringSave()
  Form().setInterval('27')
  await acknowledge(latest)
  expect(Form().intervalRaw).toBe('27')
  expect(Form().conflict).toBe(latest === 24 ? undefined : 'confirm')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [interval]: 27, expected: { [interval]: latest }, command_id: commandId })
})

it.each(['committed', 'cancelled', 'rejected'] as const)(
  'reconciles a persisted request after a detached %s receipt and a failed read', async outcome => {
    const command = { [interval]: 24, expected: { [interval]: 15 }, command_id: 'c'.repeat(32) }
    const key = 'cyxcbot_push_settings_' + hooks.account
    const removeItem = vi.fn()
    vi.stubGlobal('sessionStorage', {
      getItem: (name: string) => name === key ? JSON.stringify({ command, cancelling: outcome === 'cancelled' }) : null,
      setItem: vi.fn(), removeItem,
    })
    const latest = snapshot({ [interval]: 15 }, 3)
    hooks.data = latest
    hooks.effects = true
    expect(Form().intervalRaw).toBe('24')
    if (outcome === 'cancelled') {
      cancel.mockResolvedValueOnce({ ...latest, command_id: command.command_id, command_version: null, cancelled: true })
    } else if (outcome === 'rejected') {
      write.mockRejectedValueOnce(new ApiClientError('版本冲突', 409, 'push_settings_rejected'))
    } else {
      write.mockResolvedValueOnce({
        ...snapshot({ [interval]: 24 }, 1), command_id: command.command_id, command_version: 1, replayed: true, push_applied: true,
      })
    }
    const retry = Form().save()
    expect(outcome === 'cancelled' ? cancel : write).toHaveBeenCalledExactlyOnceWith(command)
    hooks.detach()
    hooks.state = []
    hooks.isPending = false
    Form().setTimeout('5')
    await retry
    expect(removeItem).toHaveBeenCalledWith(key)
    expect(Form().rechecking).toBe(true)
    read.mockRejectedValueOnce(new Error('读取失败')).mockResolvedValueOnce(latest)
    await Form().verify()
    expect(Form().loadError).toBe('读取失败')
    await Form().verify()
    expect(Form().rechecking).toBe(false)
    expect(Form().intervalRaw).toBe(outcome === 'committed' ? '15' : '24')
    expect(Form().timeoutRaw).toBe('5')
    expect(Form().conflict).toBe(outcome === 'rejected' ? 'confirm' : undefined)
    await Form().save()
    expect(write).toHaveBeenLastCalledWith({
      [timeout]: 5, ...(outcome === 'committed' ? {} : { [interval]: 24 }),
      expected: { [timeout]: 90, ...(outcome === 'committed' ? {} : { [interval]: 15 }) },
      command_id: commandId,
    })
    expect(write.mock.lastCall?.[0].command_id).not.toBe(command.command_id)
  },
)

it('retires only untouched fields when cancellation confirms a superseded write', async () => {
  write.mockRejectedValueOnce(new Error('保存超时'))
  Form().setInterval('24')
  Form().setTimeout('0')
  await Form().save()
  hooks.state = []
  hooks.data = snapshot({ [interval]: 24, [timeout]: 0 }, 2)
  Form().setTimeout('5')
  cancel.mockResolvedValueOnce(resolved(snapshot({ [timeout]: 0 }, 3), false))
  await Form().save()
  expect(Form().intervalRaw).toBe('2')
  expect(Form().timeoutRaw).toBe('5')
  expect(Form().conflict).toBeUndefined()
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 5, expected: { [timeout]: 0 }, command_id: commandId })
})

it.each([1, 24])('retires a committed interval of %i on unsynced replay before another field is saved', async value => {
  hooks.data = snapshot({ [interval]: 15 }, 0)
  Form().setInterval(String(value))
  const unsynced = (version: number) => ({
    ...snapshot({ [interval]: value, [timeout]: version === 1 ? 90 : 10 }, version),
    push_applied: false, push_synced: false, command_version: 1, push_effective_version: 0,
    push_effective: snapshot({ [interval]: 15 }, 0).push_effective, replayed: version === 2,
  })
  write.mockImplementationOnce(async cmd => ({ ...unsynced(1), command_id: cmd.command_id }))
  await Form().save()
  expect(Form().retry).toBe(true)
  write.mockImplementationOnce(async cmd => ({ ...unsynced(2), command_id: cmd.command_id }))
  await Form().save()
  expect(write.mock.calls[1][0]).toEqual(write.mock.calls[0][0])
  expect(Form().pending).toBeUndefined()
  expect(Form().error).toContain('尚未确认')
  read.mockResolvedValueOnce(snapshot({ [interval]: 15, [timeout]: 10 }, 3))
  await Form().verify()
  expect(Form().intervalRaw).toBe('15')
  Form().setTimeout('11')
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 11, expected: { [timeout]: 10 }, command_id: commandId })
})
