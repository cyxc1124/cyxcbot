import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { bindAdminSession } from '../api/client'
import { PushBacklogModal } from '../components/PushBacklogModal'
import { DashboardPage } from './Dashboard'

const hooks = vi.hoisted(() => ({
  state: [] as unknown[],
  index: 0,
  effects: [] as (() => void | (() => void))[],
  navigate: vi.fn(),
  admin: true,
}))

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(),
  useState(initial: unknown) {
    const state = hooks.state
    const index = hooks.index++
    if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial
    return [state[index], (value: unknown) => {
      state[index] = typeof value === 'function' ? value(state[index]) : value
    }]
  },
  useEffect(effect: () => void | (() => void)) { hooks.effects.push(effect) },
}))
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => ({ user: { is_admin: hooks.admin } }) }))
vi.mock('react-router-dom', () => ({
  useNavigate: () => hooks.navigate,
  Link: ({ children }: { children: string }) => children,
}))

const summary = vi.fn<(signal: AbortSignal) => Promise<Response>>()
const monitor = vi.fn<() => Promise<Response>>()
const fetchMock = vi.fn((path: string, init: RequestInit) => {
  if (path === '/api/v1/push/summary') {
    expect(new Headers(init.headers).get('X-Cyxcbot-Expected-Admin')).toBe('admin')
    return summary(init.signal!)
  }
  if (path === '/api/v1/monitors/status') return monitor()
  if (path === '/api/v1/monitors/system') return Response.json({
    process_cpu_percent: 10, process_memory_mb: 256, cpu_count: 4, cpu_percent: 25,
    memory_limit_mb: null, memory_percent: 50, memory_used_mb: 2048, memory_total_mb: 4096,
    db_size_mb: 4, log_size_mb: 2, disk_percent: 28,
  })
  if (path.startsWith('/api/v1/monitors/')) return Response.json({ enabled: true, target_count: 1, checks_total: 3 })
  return Response.json(null)
})
const count = (pending_count: number) => Response.json({ pending_count })
let cleanups: (() => void)[] = []

function render() {
  hooks.index = 0
  hooks.effects = []
  const page = DashboardPage()
  return {
    html: renderToStaticMarkup(page),
    dialog: PushBacklogModal(page.props.children[1].props),
  }
}

async function enter() {
  hooks.state = []
  render()
  for (const effect of hooks.effects) {
    const cleanup = effect()
    if (cleanup) cleanups.push(cleanup)
  }
  await vi.advanceTimersByTimeAsync(0)
  return render()
}

function leave() {
  cleanups.forEach(cleanup => cleanup())
  cleanups = []
}

async function poll(next: Response) {
  summary.mockResolvedValueOnce(next)
  await vi.advanceTimersByTimeAsync(30000)
  return render()
}

beforeEach(() => {
  bindAdminSession('admin', vi.fn())
  hooks.admin = true
  vi.clearAllMocks()
  vi.useFakeTimers()
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('localStorage', { getItem: () => null })
  monitor.mockImplementation(async () => Response.json({ running: false, uptime_seconds: 0 }))
  summary.mockImplementation(async () => count(12))
})

afterEach(() => {
  leave()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  expect(fetchMock.mock.calls.every(([, options]) => (options.method ?? 'GET') === 'GET')).toBe(true)
})

describe('Dashboard backlog reminder', () => {
  it('does not request or display a summary to a non-admin', async () => {
    hooks.admin = false
    expect((await enter()).dialog).toBeNull()
    await vi.advanceTimersByTimeAsync(60000)
    expect(summary).not.toHaveBeenCalled()
    expect(render().dialog).toBeNull()
  })

  it('shows the live count before the monitors load, keeps it on failure and closes on zero', async () => {
    let finish!: (value: Response) => void
    monitor.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const { html } = await enter()
    expect(html).toContain('加载中')
    expect(html).toContain('还有 12 条消息')
    expect((await poll(count(3))).html).toContain('还有 3 条消息')
    finish(Response.json({ running: false, uptime_seconds: 0 }))
    const failed = await poll(new Response(null, { status: 503 }))
    expect(failed.html).toContain('运行概览')
    expect(failed.html).toContain('还有 3 条消息')
    expect((await poll(count(0))).dialog).toBeNull()
    expect((await poll(count(1))).html).toContain('还有 1 条消息')
  })

  it('replaces a stalled request without letting its late result hide a new backlog', async () => {
    let finish!: (value: Response) => void
    summary.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const { html, dialog } = await enter()
    expect(html).toContain('运行概览')
    expect(dialog).toBeNull()
    expect((await poll(count(6))).html).toContain('还有 6 条消息')
    expect(summary.mock.calls[0][0].aborted).toBe(true)
    finish(count(0))
    await vi.advanceTimersByTimeAsync(0)
    expect(render().html).toContain('还有 6 条消息')
    leave()
    expect(summary.mock.calls[1][0].aborted).toBe(true)
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each(['稍后处理', '关闭', 'Esc', '遮罩'])('dismisses via %s until cleared or revisited', async (action) => {
    summary.mockResolvedValueOnce(count(0))
    expect((await enter()).dialog).toBeNull()
    const { dialog } = await poll(count(2))
    const [header, , footer] = dialog!.props.children.props.children
    if (action === '稍后处理') footer.props.children[0].props.onClick()
    if (action === '关闭') header.props.children[1].props.onClick()
    if (action === 'Esc') dialog!.props.onCancel({ preventDefault: vi.fn() })
    if (action === '遮罩') dialog!.props.onClick({ target: dialog, currentTarget: dialog })
    expect(render().dialog).toBeNull()
    expect((await poll(new Response(null, { status: 503 }))).dialog).toBeNull()
    expect((await poll(count(5))).dialog).toBeNull()
    expect(hooks.navigate).not.toHaveBeenCalled()
    leave()
    expect((await enter()).dialog).not.toBeNull()
    render().dialog!.props.onCancel({ preventDefault: vi.fn() })
    expect((await poll(count(0))).dialog).toBeNull()
    expect((await poll(count(8))).html).toContain('还有 8 条消息')
  })

  it('opens a native modal, wraps keyboard focus and navigates to the unfiltered queue', async () => {
    const { dialog } = await enter()
    const { ref, onKeyDown, children } = dialog!.props
    const style = { overflow: 'auto' }
    vi.stubGlobal('document', { body: { style } })
    const buttons = [{ focus: vi.fn() }, { focus: vi.fn() }, { focus: vi.fn() }]
    const currentTarget = { showModal: vi.fn(), close: vi.fn(), querySelectorAll: () => buttons }
    const close = ref(currentTarget)
    expect(currentTarget.showModal).toHaveBeenCalledOnce()
    expect(style.overflow).toBe('hidden')
    const event = { key: 'Tab', currentTarget, preventDefault: vi.fn() }
    onKeyDown({ ...event, target: buttons[0], shiftKey: true })
    expect(buttons[2].focus).toHaveBeenCalledOnce()
    onKeyDown({ ...event, target: buttons[2], shiftKey: false })
    expect(buttons[0].focus).toHaveBeenCalledOnce()
    onKeyDown({ ...event, target: buttons[1], shiftKey: false })
    expect(event.preventDefault).toHaveBeenCalledTimes(2)
    children.props.children[2].props.children[1].props.onClick()
    expect(hooks.navigate).toHaveBeenCalledExactlyOnceWith('/push/queue')
    expect(render().dialog).toBeNull()
    close()
    expect(currentTarget.close).toHaveBeenCalledOnce()
    expect(style.overflow).toBe('auto')
  })
})
