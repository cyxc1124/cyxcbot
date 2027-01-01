import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { SettingsRustRconPage } from './SettingsRustRcon'

vi.mock('../../hooks/useListState', () => ({ useListScroll: () => undefined }))
vi.mock('../../hooks/useConfirmDiscard', () => ({ useConfirmDiscard: () => vi.fn() }))
vi.mock('../../components/UnsavedChanges', () => ({ UnsavedChanges: () => null }))
vi.mock('../../hooks/useRustRconBindings', () => ({
  useRustRconBindings: () => ({
    bindings: [{
      id: 1, alias: 'server', host: 'example.invalid', port: 28016, name: 'Test', enabled: true,
      allowed_qq_ids: ['1'], password: { configured: true, unreadable: true, preview: null },
    }],
    showForm: false, deleteTarget: null, togglingIds: new Set(),
  }),
}))

describe('RCON credentials', () => {
  it('distinguishes unreadable from masked or missing passwords', () => {
    const html = renderToStaticMarkup(<SettingsRustRconPage />)
    expect(html).toContain('无法解密')
    expect(html).not.toContain('****')
    expect(html).not.toContain('>已配置<')
  })
})
