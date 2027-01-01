import { Children, isValidElement, useState, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getAiImageCache } from '../../api/client'
import type { Settings } from '../../api/types'
import { AiImageCacheSettingsCard } from './AiImageCacheSettingsCard'
import { useSettingsForm } from './SettingsContext'

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(), useState: vi.fn(), useContext: () => null,
}))
vi.mock('./SettingsContext', () => ({ useSettingsForm: vi.fn() }))
vi.mock('../../api/client', async (original) => ({
  ...await original<typeof import('../../api/client')>(),
  getAiImageCache: vi.fn(),
}))
const showToast = vi.fn()
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast }) }))

function elements(node: ReactNode): Record<string, unknown>[] {
  return Children.toArray(node).flatMap((child) => isValidElement<Record<string, unknown>>(child)
    ? [child.props, ...elements(child.props.children as ReactNode)] : [])
}

let state: unknown[]
let stateIndex: number
let settings: Partial<Settings>
const savePartial = vi.fn()
const setSaveError = vi.fn()
const hasDraft = vi.hoisted(() => vi.fn())
vi.mock('../../hooks/useConfirmDiscard', async original => ({
  ...await original<typeof import('../../hooks/useConfirmDiscard')>(),
  useHasDraft: () => hasDraft,
}))
const onSaved = vi.fn()

function renderCard() {
  stateIndex = 0
  return AiImageCacheSettingsCard({ onSaved })
}

function find(predicate: (item: Record<string, unknown>) => boolean) {
  return elements(renderCard()).find(predicate)!
}

function setLimit(value: string) {
  ;(find((item) => item.id === 'ai-image-cache-max-entries').onChange as (event: unknown) => void)({ target: { value } })
}

function submit(element = { isConnected: true }) {
  ;(find((item) => Boolean(item.onSubmit)).onSubmit as (event: unknown) => void)({
    preventDefault: vi.fn(), currentTarget: element,
  })
}

function dialog() {
  return elements(renderCard()).find((item) => item.title === '调低缓存上限并清理记录')
}

describe('AI image cache settings', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    state = []
    settings = { ai_image_cache_enabled: true, ai_image_cache_max_entries: 500 }
    vi.mocked(useState).mockImplementation(((initial: unknown) => {
      const index = stateIndex++
      if (!(index in state)) state[index] = typeof initial === 'function' ? (initial as () => unknown)() : initial
      return [state[index], (next: unknown) => {
        state[index] = typeof next === 'function' ? (next as (value: unknown) => unknown)(state[index]) : next
      }]
    }) as typeof useState)
    vi.mocked(useSettingsForm).mockImplementation(() => ({
      settings, setSaveError, savePartial, saving: false, formDisabled: false,
    }) as unknown as ReturnType<typeof useSettingsForm>)
    savePartial.mockResolvedValue(true)
    vi.mocked(getAiImageCache).mockResolvedValue({
      items: [], total: 300, unedited_total: 120, page: 1, page_size: 1,
    })
  })

  it('shows the saved switch and limit', () => {
    const html = renderToStaticMarkup(renderCard())
    expect(html).toContain('启用检测缓存')
    expect(html).toContain('aria-checked="true"')
    expect(html).toContain('value="500"')
  })

  it('saves the switch and limit together, then refreshes the list', async () => {
    ;(find((item) => item.ariaLabelledBy === 'ai-image-cache-enabled').onChange as (checked: boolean) => void)(false)
    setLimit('120')
    submit()
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledOnce())
    expect(getAiImageCache).toHaveBeenCalledWith(1, 1)
    expect(dialog()).toBeUndefined()
    expect(savePartial).toHaveBeenCalledWith({ ai_image_cache_enabled: false, ai_image_cache_max_entries: 120 })
  })

  it('previews only the excess unedited rows and keeps the draft on cancel', async () => {
    setLimit('100')
    submit()
    await vi.waitFor(() => expect(dialog()).toBeDefined())
    expect(renderToStaticMarkup(renderCard())).toContain('预计立即清理 20 条记录')
    expect(savePartial).not.toHaveBeenCalled()
    ;(dialog()!.onCancel as () => void)()
    expect(dialog()).toBeUndefined()
    expect(find((item) => item.id === 'ai-image-cache-max-entries').value).toBe('100')
    expect(onSaved).not.toHaveBeenCalled()

    submit()
    await vi.waitFor(() => expect(dialog()).toBeDefined())
    expect(savePartial).not.toHaveBeenCalled()
    ;(dialog()!.onConfirm as () => void)()
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledOnce())
    expect(savePartial).toHaveBeenCalledExactlyOnceWith({ ai_image_cache_max_entries: 100 })
    expect(dialog()).toBeUndefined()
  })

  it('checks reply drafts after counting and again before confirmation', async () => {
    setLimit('100')
    submit()
    hasDraft.mockReturnValue(true)
    await vi.waitFor(() => expect(setSaveError).toHaveBeenCalledWith(expect.stringContaining('未保存的检测回复')))
    expect(dialog()).toBeUndefined()
    expect(savePartial).not.toHaveBeenCalled()
    hasDraft.mockReturnValue(false)
    submit()
    await vi.waitFor(() => expect(dialog()).toBeDefined())
    hasDraft.mockReturnValue(true)
    ;(dialog()!.onConfirm as () => void)()
    expect(savePartial).not.toHaveBeenCalled()
    expect(onSaved).not.toHaveBeenCalled()
    expect(dialog()).toBeUndefined()
  })

  it('allows a harmless change while a reply is being edited', async () => {
    hasDraft.mockReturnValue(true)
    setLimit('400')
    submit()
    await vi.waitFor(() => expect(savePartial).toHaveBeenCalledWith({ ai_image_cache_max_entries: 400 }))
    expect(dialog()).toBeUndefined()
  })

  it('does not submit an unchanged limit', () => {
    setLimit('500')
    submit()
    expect(savePartial).not.toHaveBeenCalled()
    expect(getAiImageCache).not.toHaveBeenCalled()
  })

  it.each(['600'])('skips the preview without lowering the limit to %s', async (value) => {
    setLimit(value)
    submit()
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledOnce())
    expect(getAiImageCache).not.toHaveBeenCalled()
    expect(dialog()).toBeUndefined()
  })

  it('does not save on a failed count or after leaving the page', async () => {
    vi.mocked(getAiImageCache).mockRejectedValueOnce(new Error('统计失败'))
    setLimit('140')
    submit()
    await vi.waitFor(() => expect(showToast).toHaveBeenCalledWith('error', '统计失败'))
    submit({ isConnected: false })
    await vi.waitFor(() => expect(getAiImageCache).toHaveBeenCalledTimes(2))
    expect(savePartial).not.toHaveBeenCalled()
    expect(onSaved).not.toHaveBeenCalled()
  })

  it('requires confirmation when an older server cannot exclude edited rows', async () => {
    vi.mocked(getAiImageCache).mockResolvedValue({ items: [], total: 250, page: 1, page_size: 1 })
    setLimit('120')
    submit()
    await vi.waitFor(() => expect(dialog()).toBeDefined())
    expect(renderToStaticMarkup(renderCard())).toContain('可能会清理')
    expect(savePartial).not.toHaveBeenCalled()
  })

  it('keeps the edited limit without refreshing the list if saving fails', async () => {
    savePartial.mockResolvedValueOnce(false)
    setLimit('110')
    submit()
    await vi.waitFor(() => expect(dialog()).toBeDefined())
    ;(dialog()!.onConfirm as () => void)()
    await vi.waitFor(() => expect(dialog()).toBeUndefined())
    expect(onSaved).not.toHaveBeenCalled()
    expect(find((item) => item.id === 'ai-image-cache-max-entries').value).toBe('110')
  })

  it.each(['0', '10001', '1.5', ''])('rejects %j as the limit', (value) => {
    setLimit(value)
    submit()
    expect(showToast).toHaveBeenCalledWith('error', '最多保留条数须为 1–10000 的整数')
    expect(savePartial).not.toHaveBeenCalled()
    expect(onSaved).not.toHaveBeenCalled()
  })
})
