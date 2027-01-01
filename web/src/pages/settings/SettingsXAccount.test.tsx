import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { SettingsXAccountPage } from './SettingsXAccount'

vi.mock('./SettingsContext', () => ({
  useSettingsForm: () => ({
    settings: { x_api_bearer: { configured: true, unreadable: true, preview: null } },
    formDisabled: false,
  }),
}))
vi.mock('./ProxySettingCard', () => ({ ProxySettingCard: () => null }))
vi.mock('../../components/UnsavedChanges', () => ({ UnsavedChanges: () => null }))
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))

describe('saved X token', () => {
  it('allows replacing or clearing an unreadable token without claiming it is usable', () => {
    const html = renderToStaticMarkup(<SettingsXAccountPage />)
    expect(html).toContain('已保存但无法解密')
    expect(html).toContain('清除 Token')
    expect(html).toContain('保存 Token')
    expect(html).toMatch(/<button[^>]*disabled[^>]*>测试已保存的 Token/)
    expect(html).not.toContain('>已配置<')
  })
})
