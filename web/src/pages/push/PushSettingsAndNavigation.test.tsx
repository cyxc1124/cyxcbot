import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings } from '../../api/types'
import { Layout } from '../../components/Layout'
import { PushSettingsPage } from './PushSettingsPage'

const hooks = vi.hoisted(() => ({
  state: [] as unknown[],
  index: 0,
  load: async () => {},
  showToast: vi.fn(),
  pathname: '/',
}))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useCallback: (callback: unknown) => callback,
  useRef: (current: unknown) => ({ current }),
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
vi.mock('../../hooks/useMountAsync', () => ({
  useMountAsync: (load: typeof hooks.load) => { hooks.load = load },
}))
vi.mock('../../api/client', () => ({
  ApiClientError: class extends Error {},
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

const initial = {
  push_target_interval_seconds: 2,
  push_auto_rate_limit_enabled: false,
  dynamic_online_push_timeout_minutes: 0,
}

beforeEach(() => {
  vi.resetAllMocks()
  hooks.state = []
  hooks.index = 0
  hooks.pathname = '/'
  vi.mocked(getPushSettings).mockResolvedValue(initial)
})

afterEach(() => { vi.unstubAllGlobals() })

async function openSettings() {
  PushSettingsPage()
  await hooks.load()
  return form()
}

function form() {
  hooks.index = 0
  const page = PushSettingsPage()
  const settings = page.props.children.find((child: { type: string }) => child.type === 'form')
  const [interval, limit, timeout, alert] = settings.props.children
  return {
    interval: interval.props.children[1].props,
    limit: limit.props.children[1].props,
    timeout: timeout.props.children[1].props,
    error: alert && alert.props.children,
    save: () => settings.props.onSubmit({ preventDefault: vi.fn() }),
  }
}

it('patches only changed settings and adopts the server values saved by another admin', async () => {
  let server = { ...initial }
  vi.mocked(updatePushSettings).mockImplementation(async changes => (server = { ...server, ...changes }))
  const page = await openSettings()
  server = { ...server, push_target_interval_seconds: 3600, push_auto_rate_limit_enabled: true }
  page.timeout.onChange({ target: { value: '10080' } })
  form().save()
  await Promise.resolve()
  expect(updatePushSettings).toHaveBeenCalledExactlyOnceWith({ dynamic_online_push_timeout_minutes: 10080 })
  expect(form().interval.value).toBe('3600')
  expect(form().limit.checked).toBe(true)
  form().save()
  expect(updatePushSettings).toHaveBeenCalledOnce()

  form().limit.onChange(false)
  form().timeout.onChange({ target: { value: '0' } })
  form().save()
  expect(updatePushSettings).toHaveBeenLastCalledWith({
    push_auto_rate_limit_enabled: false,
    dynamic_online_push_timeout_minutes: 0,
  })
})

it('validates before saving and skips reverted edits and equivalent numbers', async () => {
  const page = await openSettings()
  page.interval.onChange({ target: { value: '0' } })
  form().save()
  expect(form().error).toContain('1–3600')
  page.interval.onChange({ target: { value: '02' } })
  page.limit.onChange(true)
  form().limit.onChange(false)
  form().save()
  expect(form().error).toBeFalsy()
  expect(hooks.showToast).toHaveBeenCalledWith('info', expect.any(String))
  expect(updatePushSettings).not.toHaveBeenCalled()
})

it('retains the edits and the last saved values for a retry after failure', async () => {
  vi.mocked(updatePushSettings).mockRejectedValueOnce(new Error('保存失败'))
  const page = await openSettings()
  page.limit.onChange(true)
  form().save()
  await Promise.resolve()
  expect(hooks.showToast).toHaveBeenCalledWith('error', '保存失败')
  expect(form().limit.checked).toBe(true)
  vi.mocked(updatePushSettings).mockResolvedValueOnce({ ...initial, push_auto_rate_limit_enabled: true })
  form().save()
  expect(updatePushSettings).toHaveBeenCalledTimes(2)
  expect(updatePushSettings).toHaveBeenLastCalledWith({ push_auto_rate_limit_enabled: true })
})

it('locks during a save and keeps an input event arriving after submission for the next patch', async () => {
  let finish!: (value: PushSettings) => void
  vi.mocked(updatePushSettings).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const page = await openSettings()
  page.interval.onChange({ target: { value: '60' } })
  form().save()
  expect(form().interval.disabled).toBe(true)
  form().save()
  expect(updatePushSettings).toHaveBeenCalledExactlyOnceWith({ push_target_interval_seconds: 60 })
  page.interval.onChange({ target: { value: '120' } })
  finish({ ...initial, push_target_interval_seconds: 60 })
  await Promise.resolve()
  expect(form().interval.value).toBe('120')
  expect(form().interval.disabled).toBe(false)
  vi.mocked(updatePushSettings).mockResolvedValueOnce({ ...initial, push_target_interval_seconds: 120 })
  form().save()
  expect(updatePushSettings).toHaveBeenLastCalledWith({ push_target_interval_seconds: 120 })
})

it('closes the mobile menu when the dashboard navigates to the queue without a sidebar click', () => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn() })
  function layout() {
    hooks.index = 0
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
