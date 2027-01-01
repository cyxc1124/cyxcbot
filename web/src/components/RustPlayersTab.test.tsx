import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'
import {
  getRustCheckInConfig,
  getRustPlayerOverview,
  getRustRconBindings,
  updateRustCheckInConfig,
} from '../api/client'
import { useMountAsync } from '../hooks/useMountAsync'
import { useRustPlayers as renderPlayers } from '../hooks/useRustPlayers'
import { RustPlayersTab } from './RustPlayersTab'

const hooks = vi.hoisted(() => ({ slots: [] as unknown[], cursor: 0, showToast: vi.fn() }))
vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useContext: () => null,
  useLayoutEffect: vi.fn(),
  useState(initial: unknown) {
    const index = hooks.cursor++
    if (!(index in hooks.slots)) hooks.slots[index] = typeof initial === 'function' ? initial() : initial
    return [hooks.slots[index], (next: unknown) => {
      hooks.slots[index] = typeof next === 'function' ? next(hooks.slots[index]) : next
    }]
  },
  useCallback: <T,>(callback: T) => callback,
  useMemo: <T,>(factory: () => T) => factory(),
}))
vi.mock('../api/client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../api/client')>(),
  getRustCheckInConfig: vi.fn(), getRustPlayerOverview: vi.fn(),
  getRustRconBindings: vi.fn(), updateRustCheckInConfig: vi.fn(),
}))
vi.mock('../hooks/useMountAsync', () => ({ useMountAsync: vi.fn() }))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => hooks }))

function render() {
  hooks.cursor = 0
  return renderPlayers()
}

function page() {
  hooks.cursor = 0
  return renderToStaticMarkup(RustPlayersTab())
}

async function mount() {
  render()
  await Promise.all(vi.mocked(useMountAsync).mock.calls.map(([load]) => load()))
}

const rules = {
  min_points: 17, max_points: 42, online_bonus_points: 90,
  steam_bind_bonus_points: 250, rcon_binding_id: 7,
}

beforeEach(() => {
  vi.resetAllMocks()
  hooks.slots = []
  vi.mocked(getRustPlayerOverview).mockResolvedValue({
    items: [{ group_id: '101', user_id: '202', points: 18, steam_id: null }],
  })
  vi.mocked(getRustCheckInConfig).mockResolvedValue(rules)
  vi.mocked(getRustRconBindings).mockResolvedValue([{
    id: 7, alias: 'server', name: '七服', enabled: true, host: 'localhost', port: 28016,
    password: { configured: true, preview: null }, allowed_qq_ids: [], created_at: '', updated_at: '',
  }])
  vi.mocked(updateRustCheckInConfig).mockImplementation(async (updated) => updated)
})

it.each(['rules', 'bindings'])('blocks unread %s and restores the configured server on retry', async (source) => {
  if (source === 'rules') vi.mocked(getRustCheckInConfig).mockRejectedValueOnce(new Error('签到规则读取失败'))
  else vi.mocked(getRustRconBindings).mockRejectedValueOnce(new Error('服务器读取失败'))
  await mount()
  expect(page()).toContain('重试')
  expect(page()).toMatch(/<button[^>]*disabled[^>]*>保存配置<\/button>/)
  expect(render().dirty).toBe(false)
  expect(render().items[0]?.user_id).toBe('202')
  await render().handleSaveConfig()
  render().retryConfig()
  await render().handleSaveConfig()
  expect(updateRustCheckInConfig).not.toHaveBeenCalled()
  await vi.waitFor(() => expect(render().configDisabled).toBe(false))
  expect(getRustPlayerOverview).toHaveBeenCalledOnce()
  expect(page()).toContain('七服')
  expect(render().configForm).toEqual({
    min_points: '17', max_points: '42', online_bonus_points: '90',
    steam_bind_bonus_points: '250', rcon_binding_id: '7',
  })
  expect(render().dirty).toBe(false)
  render().setConfigForm((form) => ({ ...form, max_points: '60' }))
  expect(render().dirty).toBe(true)
  await render().handleSaveConfig()
  expect(updateRustCheckInConfig).toHaveBeenCalledExactlyOnceWith({ ...rules, max_points: 60 })
  expect(render().dirty).toBe(false)
})

it('keeps edited player points dirty when retrying and saving the rules', async () => {
  vi.mocked(getRustCheckInConfig).mockRejectedValueOnce(new Error('签到规则读取失败'))
  await mount()
  render().setDraftPoints({ '101:202': '35' })
  expect(render().dirty).toBe(true)
  render().retryConfig()
  await vi.waitFor(() => expect(render().configDisabled).toBe(false))
  render().setConfigForm((form) => ({ ...form, max_points: '060' }))
  await render().handleSaveConfig()
  expect(render().configForm.max_points).toBe('60')
  expect(render().draftPoints['101:202']).toBe('35')
  expect(render().dirty).toBe(true)
  render().setDraftPoints({ '101:202': '18' })
  expect(render().dirty).toBe(false)
})

it('keeps the loaded rules and draft while retrying just the player list', async () => {
  vi.mocked(getRustPlayerOverview).mockRejectedValueOnce(new Error('玩家列表读取失败'))
  await mount()
  expect(page()).toContain('玩家列表读取失败')
  expect(render().configDisabled).toBe(false)
  render().setConfigForm((form) => ({ ...form, online_bonus_points: '120' }))
  render().retryLoad()
  await vi.waitFor(() => expect(render().items).toHaveLength(1))
  expect(render().dirty).toBe(true)
  expect(getRustCheckInConfig).toHaveBeenCalledOnce()
  expect(getRustRconBindings).toHaveBeenCalledOnce()
  await render().handleSaveConfig()
  expect(updateRustCheckInConfig).toHaveBeenCalledExactlyOnceWith({ ...rules, online_bonus_points: 120 })
  expect(render().dirty).toBe(false)
})

it('keeps an unavailable explicit binding visible until the operator chooses a replacement', async () => {
  vi.mocked(getRustRconBindings).mockResolvedValue([])
  await mount()
  expect(page()).toContain('绑定 #7 不可用')
  await render().handleSaveConfig()
  expect(updateRustCheckInConfig).not.toHaveBeenCalled()
  render().setConfigForm((form) => ({ ...form, rcon_binding_id: '0' }))
  await render().handleSaveConfig()
  expect(updateRustCheckInConfig).toHaveBeenCalledExactlyOnceWith({ ...rules, rcon_binding_id: 0 })
})
