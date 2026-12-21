import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ApiClientError, getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings, PushSettingsValues, PushSettingsUpdate } from '../../api/types'
import { Layout } from '../../components/Layout'
import { PushSettingsPage } from './PushSettingsPage'
import { isSynced, usePushSettingsEditor } from './usePushSettingsEditor'
import { renderToStaticMarkup } from 'react-dom/server'

const hooks = vi.hoisted(() => ({
  state: [] as unknown[],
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
  useEffect: () => {},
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
  useQuery: ({ queryFn }: { queryFn: (ctx: { signal: AbortSignal }) => Promise<PushSettings> }) => ({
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
  }),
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
    constructor(message: string, status: number) { super(message); this.status = status }
  },
  getPushSettings: vi.fn(),
  updatePushSettings: vi.fn(),
}))
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast: hooks.showToast }) }))
vi.mock('../../contexts/AuthContext', () => ({ useAuth: () => ({ user: { is_admin: true } }) }))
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

const write = vi.mocked(updatePushSettings)
const read = vi.mocked(getPushSettings)
const commandId = expect.stringMatching(/^[a-f0-9]{32}$/)

beforeEach(() => {
  vi.resetAllMocks()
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

it.each([true, false])('keeps the original toggle after an unknown result, committed=%s', async committed => {
  write.mockRejectedValueOnce(new Error('504'))
  Form().setRate(true)
  await Form().save()
  Form().setRate(false)
  read.mockRejectedValueOnce(new Error('读取失败'))
  await Form().save()
  expect(page()).toContain('上次保存结果尚未核实')
  expect(Form().loadError).toBe('读取失败')
  Form().setTimeout('17')
  read.mockResolvedValueOnce(snapshot({ [rate]: committed, [interval]: 29 }))
  await Form().verify()
  expect(write).toHaveBeenCalledOnce()
  expect(Form().autoRateLimit).toBe(false)
  expect(Form().intervalRaw).toBe('29')
  expect(Form().conflict).toBe(committed ? 'confirm' : 'unknown')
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
  read.mockResolvedValueOnce(snapshot({ [rate]: true }))
  const verifying = Form().verify()
  Form().setTimeout('20')
  await verifying
  expect(Form().timeoutRaw).toBe('20')
  expect(Form().pending).toBeUndefined()
  expect(write).toHaveBeenCalledOnce()
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [timeout]: 20, expected: { [timeout]: 90 }, command_id: commandId })
  read.mockResolvedValueOnce(snapshot({ [rate]: true, [timeout]: 20 }))
  Form().setRate(false)
  await Form().save()
  await Form().save()
  expect(write).toHaveBeenLastCalledWith({ [rate]: false, expected: { [rate]: true }, command_id: commandId })
})

it('does not verify a failed or incomplete reload against the old in-memory value', async () => {
  write.mockRejectedValueOnce(new ApiClientError('重载失败', 503))
  Form().setTimeout('0')
  await Form().save()
  Form().setTimeout('90')
  read.mockResolvedValueOnce({ ...snapshot({ [timeout]: 0 }, 2), push_effective: initial, push_effective_version: 1, push_synced: false })
  await Form().save()
  expect(page()).toContain('已保存设置尚未同步')
  expect(page()).toContain('确认覆盖并保存')
  expect(Form().timeoutRaw).toBe('90')
  expect(hooks.showToast).not.toHaveBeenCalled()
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
  read.mockResolvedValueOnce({ ...snapshot({ [timeout]: 0 }, 2), push_synced: false })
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
    return { overlay, menu: header.props.children[0].props.children[1].props }
  }
  layout().menu.onClick()
  expect(layout().overlay.props['aria-label']).toBe('关闭侧边栏')
  expect(layout().menu['aria-expanded']).toBe(true)
  hooks.pathname = '/push/queue'
  layout()
  expect(layout().overlay).toBeFalsy()
  expect(layout().menu['aria-expanded']).toBe(false)
})
