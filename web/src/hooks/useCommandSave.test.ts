import { expect, it, vi } from 'vitest'
import { ApiClientError, getSettings, patchSettings, reloadCommandSettings } from '../api/client'
import type { Settings } from '../api/types'
import { COMMAND_FIELDS } from '../constants/commandAliases'
import { buildCommandPatch, buildForm } from '../pages/settings/commandsForm'
import { useCommandSave } from './useCommandSave'

const hooks = vi.hoisted(() => ({ state: [] as unknown[], index: 0, unmount: () => {} }))
vi.mock('react', () => ({
  useLayoutEffect: (mount: () => () => void) => { hooks.unmount = mount() },
  useRef: (current: boolean) => ({ current }),
  useState: (initial: unknown) => {
    const index = hooks.index++
    if (!(index in hooks.state)) hooks.state[index] = initial
    return [hooks.state[index], (value: unknown) => { hooks.state[index] = value }]
  },
}))
vi.mock('../api/client', () => ({
  ApiClientError: class extends Error {
    status: number
    constructor(message: string, status: number) { super(message); this.status = status }
  },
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
  const request = { ...prior, command_expected: prior }
  await Editor().submit(request)
  expect(Editor().unconfirmed).toEqual(request)

  const read = vi.mocked(action === 'verify' ? getSettings : reloadCommandSettings)
  read.mockRejectedValueOnce(new Error('读取失败'))
  await Editor()[action]()
  expect(Editor().unconfirmed).toEqual(request)
  expect(onRead).not.toHaveBeenCalled()

  const saved = { ...prior, command_saved: prior } as Settings
  read.mockResolvedValueOnce(saved)
  await Editor()[action]()
  expect(onRead).toHaveBeenCalledWith(saved)
  const form = buildForm(saved)
  form.live_status!.text = 'live'
  expect(buildCommandPatch(saved, form, COMMAND_FIELDS, '', Editor().unconfirmed)).toEqual({
    command_aliases: { live_status: { triggers: ['live'] } },
    command_expected: { command_aliases: { live_status: { triggers: ['直播状态', '查直播', 'live'] } } },
  })
  expect(Editor().unconfirmed).toBeUndefined()
})

it('ignores a successful delayed receipt after leaving the editor', async () => {
  hooks.state = []
  hooks.index = 0
  const onRead = vi.fn()
  const editor = useCommandSave(onRead, '已保存')
  vi.mocked(patchSettings).mockResolvedValueOnce({} as Settings)
  const attempt = editor.submit({ command_extra_prefixes: ['?'], command_expected: { command_extra_prefixes: [] } })
  hooks.unmount()
  await attempt
  expect(onRead).not.toHaveBeenCalled()
})

it('blocks stale saves on conflict until a fresh snapshot is read', async () => {
  hooks.state = []
  const onRead = vi.fn()
  function Editor() {
    hooks.index = 0
    return useCommandSave(onRead, '已保存')
  }
  const request = { command_extra_prefixes: ['?'], command_expected: { command_extra_prefixes: [] } }
  vi.mocked(patchSettings).mockClear().mockRejectedValueOnce(new ApiClientError('changed', 409))
  await Editor().submit(request)
  expect(Editor().conflict).toBe(true)
  expect(Editor().unconfirmed).toBeUndefined()
  await Editor().submit(request)
  expect(patchSettings).toHaveBeenCalledTimes(1)
  vi.mocked(getSettings).mockRejectedValueOnce(new Error('failed'))
  await Editor().verify()
  expect(Editor().conflict).toBe(true)
  const current = { command_extra_prefixes: ['#'] } as Settings
  vi.mocked(getSettings).mockResolvedValueOnce(current)
  await Editor().verify()
  expect(onRead).toHaveBeenCalledWith(current)
  expect(Editor().conflict).toBe(false)
})
