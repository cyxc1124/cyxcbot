import { expect, it, vi } from 'vitest'
import { getSettings, patchSettings, reloadCommandSettings } from '../api/client'
import type { Settings } from '../api/types'
import { COMMAND_FIELDS } from '../constants/commandAliases'
import { buildCommandPatch, buildForm } from '../pages/settings/commandsForm'
import { useCommandSave } from './useCommandSave'

const hooks = vi.hoisted(() => ({ state: [] as unknown[], index: 0 }))
vi.mock('react', () => ({
  useRef: (current: boolean) => ({ current }),
  useState: (initial: unknown) => {
    const index = hooks.index++
    if (!(index in hooks.state)) hooks.state[index] = initial
    return [hooks.state[index], (value: unknown) => { hooks.state[index] = value }]
  },
}))
vi.mock('../api/client', () => ({
  ApiClientError: class extends Error {},
  patchSettings: vi.fn(), getSettings: vi.fn(), reloadCommandSettings: vi.fn(),
}))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))

it.each(['verify', 'reload'] as const)('retires the uncertain patch only after a successful %s', async action => {
  hooks.state = []
  const onRead = vi.fn()
  function Editor() {
    hooks.index = 0
    return useCommandSave(onRead, '已保存')
  }
  const prior: NonNullable<Settings['command_saved']> = {
    command_aliases: { status: { enabled: false, triggers: ['first'] } }, command_extra_prefixes: [],
  }
  vi.mocked(patchSettings).mockRejectedValueOnce(new Error('重载失败'))
  await Editor().submit(prior)
  expect(Editor().unconfirmed).toEqual(prior)

  const read = vi.mocked(action === 'verify' ? getSettings : reloadCommandSettings)
  read.mockRejectedValueOnce(new Error('读取失败'))
  await Editor()[action]()
  expect(Editor().unconfirmed).toEqual(prior)
  expect(onRead).not.toHaveBeenCalled()

  const saved = { ...prior, command_saved: prior } as Settings
  read.mockResolvedValueOnce(saved)
  await Editor()[action]()
  expect(onRead).toHaveBeenCalledWith(saved)
  const form = buildForm(saved)
  form.live_status!.text = 'live'
  expect(buildCommandPatch(saved, form, COMMAND_FIELDS, '', Editor().unconfirmed)).toEqual({
    command_aliases: { live_status: { triggers: ['live'] } },
  })
  expect(Editor().unconfirmed).toBeUndefined()
})
