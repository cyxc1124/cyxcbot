import { expect, it, vi } from 'vitest'
import { useLinkParserPolicies } from './useLinkParserPolicies'

const state = vi.hoisted(() => ({
  values: [] as unknown[],
  cursor: 0,
  toast: vi.fn(),
}))

vi.mock('react', () => ({
  useState(initial: unknown) {
    const index = state.cursor++
    if (!(index in state.values)) state.values[index] = initial
    return [state.values[index], (update: unknown) => {
      state.values[index] = typeof update === 'function' ? update(state.values[index]) : update
    }]
  },
  useCallback: <T>(callback: T) => callback,
  useMemo: <T>(create: () => T) => create(),
}))
vi.mock('./useMountAsync', () => ({ useMountAsync: () => {} }))
vi.mock('./useLoadingOnKeyChange', () => ({ useLoadingOnKeyChange: () => [false, vi.fn()] }))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: state.toast }) }))

it('waits for all mutations and shows the committed rows after a partial failure', async () => {
  const policy = { video_enabled: false, live_enabled: false, dynamic_enabled: false, send_video_enabled: false, customized: false }
  const first = { ...policy, id: 'a' }
  const second = { ...policy, id: 'b' }
  const updated = { ...second, video_enabled: true, live_enabled: true, dynamic_enabled: true, customized: true }
  let completeUpdate!: (value: { item: typeof updated }) => void
  const lateUpdate = new Promise<{ item: typeof updated }>((resolve) => {
    completeUpdate = resolve
  })
  const loadItems = vi.fn().mockResolvedValue([first, updated])
  const updateItem = vi.fn().mockRejectedValueOnce(new Error('failed')).mockReturnValueOnce(lateUpdate)
  state.values = [[first, second]]
  state.cursor = 0

  const settings = useLinkParserPolicies({
    loadingKey: 'test',
    editable: true,
    loadItems,
    getItemId: (item: typeof first) => item.id,
    mergeItem: (_, incoming) => incoming,
    updateItem,
    resetItem: vi.fn(),
    toggleAllSuccessMessage: () => 'saved',
    toggleAllSendVideoSuccessMessage: () => 'saved',
  })
  const saving = settings.handleToggleAll(true)
  await Promise.resolve()
  expect(loadItems).not.toHaveBeenCalled()
  completeUpdate({ item: updated })
  await saving
  expect(loadItems).toHaveBeenCalledOnce()
  expect(state.values[0]).toEqual([first, updated])
  expect(state.toast).toHaveBeenCalledWith('error', '批量保存：成功 1 项，失败 1 项')
})
