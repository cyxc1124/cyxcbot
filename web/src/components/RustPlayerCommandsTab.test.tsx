import type { FormEvent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'
import { getSettings, patchSettings } from '../api/client'
import type { Settings } from '../api/types'
import { useRustPlayerCommands as renderCommands } from '../hooks/useRustPlayerCommands'
import { RustPlayerCommandsTab } from './RustPlayerCommandsTab'

const hooks = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: 0,
  load: () => Promise.resolve(),
  showToast: vi.fn(),
}))
vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState(initial: unknown) {
    const index = hooks.cursor++
    if (!(index in hooks.slots)) hooks.slots[index] = initial
    return [hooks.slots[index], (next: unknown) => {
      hooks.slots[index] = typeof next === 'function' ? next(hooks.slots[index]) : next
    }]
  },
  useCallback: <T,>(callback: T) => callback,
  useMemo: <T,>(factory: () => T) => factory(),
}))
vi.mock('../api/client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../api/client')>(),
  getSettings: vi.fn(), patchSettings: vi.fn(),
}))
vi.mock('../hooks/useMountAsync', () => ({
  useMountAsync: (load: () => Promise<void>) => { hooks.load = load },
}))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => hooks }))

function render() {
  hooks.cursor = 0
  return renderCommands()
}

function page() {
  hooks.cursor = 0
  return renderToStaticMarkup(RustPlayerCommandsTab())
}

const event = { preventDefault() {} } as FormEvent
const settings = {
  command_aliases: {
    rust_player_checkin: { enabled: true, triggers: ['打卡'] },
    rust_player_shop_redeem: { enabled: false, triggers: ['换物品'] },
  },
} as unknown as Settings

beforeEach(() => {
  vi.resetAllMocks()
  hooks.slots = []
  vi.mocked(getSettings).mockResolvedValue(settings)
})

it('blocks submission while loading and after failure, then patches only the edited triggers', async () => {
  vi.mocked(getSettings).mockRejectedValueOnce(new Error('读取命令失败'))
  const initial = render()
  expect(initial.dirty).toBe(false)
  const loading = hooks.load()
  expect(page()).not.toContain('<form')
  await initial.handleSubmit(event)
  await loading
  expect(page()).toContain('重试')
  expect(page()).not.toContain('<form')
  await render().handleSubmit(event)
  expect(patchSettings).not.toHaveBeenCalled()

  render().retryLoad()
  await vi.waitFor(() => expect(render().loading).toBe(false))
  expect(render().form.rust_player_checkin?.text).toBe('打卡')
  expect(render().form.rust_player_shop_redeem?.enabled).toBe(false)
  expect(render().dirty).toBe(false)
  render().updateField('rust_player_checkin', { text: ' 领取积分 \n' })
  expect(render().dirty).toBe(true)
  vi.mocked(patchSettings).mockResolvedValue({
    ...settings,
    command_aliases: {
      ...settings.command_aliases,
      rust_player_checkin: { enabled: true, triggers: ['领取积分'] },
    },
  })
  await render().handleSubmit(event)
  expect(render().dirty).toBe(false)
  await render().handleSubmit(event)
  expect(patchSettings).toHaveBeenCalledExactlyOnceWith({
    command_aliases: { rust_player_checkin: { triggers: ['领取积分'] } },
  })
  expect(render().form.rust_player_shop_redeem).toEqual({ enabled: false, text: '换物品' })
})

it('ignores whitespace-only trigger changes for both saving and navigation', async () => {
  render()
  await hooks.load()
  render().updateField('rust_player_checkin', { text: '打卡\n' })
  expect(render().dirty).toBe(false)
  await render().handleSubmit(event)
  expect(patchSettings).not.toHaveBeenCalled()
  expect(render().dirty).toBe(false)
  render().updateField('rust_player_checkin', { text: '打卡\n签到' })
  expect(render().dirty).toBe(true)
  render().updateField('rust_player_checkin', { text: '\n  打卡  \n' })
  expect(render().dirty).toBe(false)
})

it('does not send unchanged trigger words when toggling a command', async () => {
  render()
  await hooks.load()
  render().updateField('rust_player_checkin', { enabled: false, text: '打卡\n' })
  expect(render().dirty).toBe(true)
  vi.mocked(patchSettings).mockResolvedValue(settings)
  await render().handleSubmit(event)
  expect(patchSettings).toHaveBeenCalledExactlyOnceWith({
    command_aliases: { rust_player_checkin: { enabled: false } },
  })
})
