import { Children, isValidElement, useState, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { patchSettings } from '../../api/client'
import type { Settings } from '../../api/types'
import { useSettingsForm } from './SettingsContext'
import { SettingsOfficialQQPage } from './SettingsOfficialQQ'

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: vi.fn(),
}))
vi.mock('../../api/client', () => ({ patchSettings: vi.fn() }))
vi.mock('./SettingsContext', () => ({ useSettingsForm: vi.fn() }))
const showToast = vi.hoisted(() => vi.fn())
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast }) }))

function elements(node: ReactNode): Record<string, unknown>[] {
  return Children.toArray(node).flatMap((child) => isValidElement<Record<string, unknown>>(child)
    ? [child.props, ...elements(child.props.children as ReactNode)]
    : [])
}

let state: unknown[]
let stateIndex: number
const settings = {
  official_qq: {
    app_id: 'test-app',
    secret: { configured: true, preview: null },
    is_sandbox: true,
    use_websocket: false,
  },
} as Settings
let context: ReturnType<typeof useSettingsForm>

function renderPage() {
  stateIndex = 0
  return SettingsOfficialQQPage()
}

async function save() {
  const button = elements(renderPage()).find((props) => props.className === 'btn-primary')!
  ;(button.onClick as () => void)()
  await vi.waitFor(() => expect(context.setSettings).toHaveBeenCalledOnce())
}

describe('official QQ 1.7.3 settings', () => {
  beforeEach(() => {
    showToast.mockClear()
    state = []
    vi.mocked(useState).mockImplementation(((initial: unknown) => {
      const index = stateIndex++
      if (!(index in state)) state[index] = initial
      return [state[index], (next: unknown) => { state[index] = next }]
    }) as typeof useState)
    context = {
      settings,
      setSettings: vi.fn(),
      load: vi.fn(),
      formDisabled: false,
    } as unknown as ReturnType<typeof useSettingsForm>
    vi.mocked(useSettingsForm).mockReturnValue(context)
    vi.mocked(patchSettings).mockReset().mockResolvedValue({
      ...settings,
      official_qq: { ...settings.official_qq, is_sandbox: false },
    })
  })

  it('removes the sandbox control and saves legacy settings without overwriting the secret', async () => {
    const html = renderToStaticMarkup(renderPage())
    expect(html).not.toContain('official-qq-sandbox-label')
    expect(html).toContain('官方 QQ 已统一 API')
    expect(html).toContain('事件接入方式')
    expect(html).toContain('type="radio"')
    expect(html).toContain('旧版 WebSocket')

    await save()
    expect(patchSettings).toHaveBeenCalledWith({
      official_qq_is_sandbox: false,
    })
    expect(context.load).not.toHaveBeenCalled()
  })

  it('uses the saved unreadable status without refreshing or announcing a connection', async () => {
    const receipt = {
      ...settings,
      official_qq: {
        ...settings.official_qq, secret: { configured: true, preview: null, unreadable: true },
      },
    } as Settings
    vi.mocked(patchSettings).mockResolvedValueOnce(receipt)
    await save()
    expect(context.setSettings).toHaveBeenCalledWith(receipt)
    expect(context.load).not.toHaveBeenCalled()
    expect(showToast).toHaveBeenCalledExactlyOnceWith('error', expect.stringContaining('无法解密'))
  })

  it('keeps unreadable credentials separate from both usable and cleared states', () => {
    vi.mocked(useSettingsForm).mockReturnValue({
      ...context, settings: { ...settings, official_qq: {
        ...settings.official_qq, secret: { configured: true, preview: null, unreadable: true },
      } },
    })
    const html = renderToStaticMarkup(renderPage())
    expect(html).toContain('已保存但无法解密')
    expect(html).toContain('清除凭证')
    expect(html).not.toContain('已配置，留空则不修改')
  })

  it('continues to save WebSocket changes', async () => {
    const choices = elements(renderPage()).find((props) => props.label === '事件接入方式')!
    ;(choices.onChange as (value: string) => void)('websocket')

    await save()
    expect(patchSettings).toHaveBeenCalledWith({
      official_qq_is_sandbox: false,
      official_qq_use_websocket: true,
    })
  })

  it('continues to clear credentials with legacy sandbox data', async () => {
    const dialog = elements(renderPage()).find((props) => props.title === '清除官方 Bot 凭证')!
    ;(dialog.onConfirm as () => void)()
    await vi.waitFor(() => expect(context.setSettings).toHaveBeenCalledOnce())
    expect(patchSettings).toHaveBeenCalledWith({
      official_qq_app_id: '',
      official_qq_app_secret: '',
    })
  })
})
